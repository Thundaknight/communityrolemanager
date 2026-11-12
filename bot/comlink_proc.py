"""Runs swgoh-comlink inside the bot's own container.

When ENABLE_COMLINK is on, the bot starts the Comlink program that the Docker image carries,
points the SWGOH checker at it, restarts it if it stops, and shuts it down with the bot.
Comlink listens on 127.0.0.1 only, so nothing outside the container can reach it.

Comlink derives its anonymous game accounts from the app name, the server's public IP and the
port, so keep COMLINK_APP_NAME and COMLINK_PORT the same across restarts.
"""
from __future__ import annotations

import asyncio
import logging
import os
import shutil
from typing import Optional

import aiohttp

log = logging.getLogger("rolebot.comlink")

DEFAULT_BINARY = "/usr/local/bin/swgoh-comlink"


def enabled() -> bool:
    return os.environ.get("ENABLE_COMLINK", "").strip().lower() in ("1", "true", "yes", "on")


class EmbeddedComlink:
    def __init__(self) -> None:
        self.binary = os.environ.get("COMLINK_BIN", DEFAULT_BINARY)
        self.port = int(os.environ.get("COMLINK_PORT", "3000"))
        self.app_name = os.environ.get("COMLINK_APP_NAME", "arctic-academy-role-bot")
        self.url = f"http://127.0.0.1:{self.port}"
        self.process: Optional[asyncio.subprocess.Process] = None
        self.restarts = 0
        self._supervisor: Optional[asyncio.Task] = None
        self._stopping = False

    async def start(self) -> bool:
        """Start Comlink and wait until it answers. Returns False if it can't be started."""
        if not (os.path.isfile(self.binary) or shutil.which(self.binary)):
            log.warning("ENABLE_COMLINK is on but %s is missing; SWGOH checks will fail.", self.binary)
            return False
        # An explicit COMLINK_URL (a separate Comlink container) wins over the built-in one.
        os.environ.setdefault("COMLINK_URL", self.url)
        self._stopping = False
        await self._spawn()
        self._supervisor = asyncio.create_task(self._supervise(), name="comlink-supervisor")
        if await self.wait_ready():
            log.info("Built-in Comlink is listening on %s", self.url)
            return True
        log.warning("Built-in Comlink did not answer on %s within the wait time.", self.url)
        return False

    async def _spawn(self) -> None:
        env = {**os.environ, "APP_NAME": self.app_name, "PORT": str(self.port)}
        self.process = await asyncio.create_subprocess_exec(
            self.binary, env=env, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT
        )
        asyncio.create_task(self._pump(self.process), name="comlink-log")

    async def _pump(self, process: asyncio.subprocess.Process) -> None:
        """Copy Comlink's output into the bot's log, with per-request lines at debug level."""
        assert process.stdout is not None
        async for raw in process.stdout:
            line = raw.decode("utf-8", "replace").rstrip()
            if line:
                log.log(logging.DEBUG if '"POST /' in line or '"GET /' in line else logging.INFO, "%s", line)

    async def _supervise(self) -> None:
        delay = 5
        while not self._stopping:
            assert self.process is not None
            code = await self.process.wait()
            if self._stopping:
                return
            self.restarts += 1
            log.warning("Comlink stopped (exit code %s); restarting in %ss.", code, delay)
            await asyncio.sleep(delay)
            delay = min(delay * 2, 60)
            if self._stopping:
                return
            try:
                await self._spawn()
            except OSError as exc:
                log.error("Could not restart Comlink: %s", exc)

    async def wait_ready(self, timeout: float = 20) -> bool:
        deadline = asyncio.get_running_loop().time() + timeout
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=3)) as session:
            while asyncio.get_running_loop().time() < deadline:
                try:
                    async with session.get(f"{self.url}/enums") as resp:
                        if resp.status == 200:
                            return True
                except (aiohttp.ClientError, TimeoutError):
                    pass
                await asyncio.sleep(0.5)
        return False

    async def stop(self) -> None:
        self._stopping = True
        if self._supervisor is not None:
            self._supervisor.cancel()
        process = self.process
        if process is not None and process.returncode is None:
            process.terminate()
            try:
                await asyncio.wait_for(process.wait(), timeout=5)
            except asyncio.TimeoutError:
                process.kill()
                await process.wait()
