from __future__ import annotations

from shannon.api.routes.health import Role


class FakeLiveness:
    """What /health asks the process about itself, with each answer dictated."""

    role: Role = "main"

    def __init__(
        self,
        *,
        database: bool = True,
        worker: bool = True,
        bot: bool = True,
        poller: bool | None = True,
        flusher: bool | None = True,
        reminders: bool | None = True,
        role: Role = "main",
    ) -> None:
        self.role = role
        self.database = database
        self.worker = worker
        self.bot = bot
        self.poller = poller
        self.flusher = flusher
        self.reminders = reminders

    async def database_reachable(self) -> bool:
        return self.database

    def worker_running(self) -> bool:
        return self.worker

    def bot_connected(self) -> bool:
        return self.bot

    def poller_running(self) -> bool | None:
        return self.poller

    def flusher_running(self) -> bool | None:
        return self.flusher

    def reminders_running(self) -> bool | None:
        return self.reminders
