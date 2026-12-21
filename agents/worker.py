"""Shared worker lifecycle runner for FastAPI lifespan and standalone execution."""

import asyncio
import logging
import signal

import httpx

from agents.bus import RedisEventBus
from agents.email_monitor import EmailMonitorAgent, get_docling_converter
from agents.extraction_agent import ExtractionValidationAgent
from agents.supervisor_agent import SupervisorLoggerAgent
from agents.warehouse_agent import WarehouseShipmentAgent
from app.config import Settings, get_settings

logger = logging.getLogger("agents.worker")


class AgentWorkerRunner:
    """Manages startup, Redis Pub-Sub subscriptions, and graceful shutdown of all 4 agents."""

    def __init__(
        self,
        settings: Settings | None = None,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        self.http_client = http_client
        self.bus: RedisEventBus | None = None
        self.stop_event = asyncio.Event()
        self.tasks: list[asyncio.Task] = []

    async def start(self) -> bool:
        """Connect to Redis, warm up Docling, and launch background agent tasks."""
        bus = RedisEventBus(self.settings.redis_url)
        try:
            await bus.ping()
        except Exception as exc:
            logger.warning(
                "Redis unavailable at %s (%s); background agent workers not started.",
                self.settings.redis_url,
                exc,
            )
            await bus.close()
            return False

        self.bus = bus
        self.stop_event.clear()

        # Pre-warm Docling layout/table models once off the event loop
        converter = await asyncio.to_thread(
            get_docling_converter, self.settings.docling_do_ocr
        )

        email_monitor = EmailMonitorAgent(
            bus=bus, settings=self.settings, converter=converter
        )
        extraction_agent = ExtractionValidationAgent(
            bus=bus, settings=self.settings, http_client=self.http_client
        )
        warehouse_agent = WarehouseShipmentAgent(
            bus=bus, settings=self.settings, http_client=self.http_client
        )
        supervisor_agent = SupervisorLoggerAgent(
            bus=bus, settings=self.settings, http_client=self.http_client
        )

        self.tasks = [
            asyncio.create_task(
                supervisor_agent.run(stop_event=self.stop_event), name="agent-supervisor"
            ),
            asyncio.create_task(
                extraction_agent.run(stop_event=self.stop_event), name="agent-extraction"
            ),
            asyncio.create_task(
                warehouse_agent.run(stop_event=self.stop_event), name="agent-warehouse"
            ),
            asyncio.create_task(
                email_monitor.run(stop_event=self.stop_event), name="agent-email-monitor"
            ),
        ]
        # Yield control briefly so Pub-Sub subscriptions register before requests arrive
        await asyncio.sleep(0.05)
        logger.info("Started all 4 multi-agent workers (Supervisor, Extraction, Warehouse, EmailMonitor).")
        return True

    async def wait(self) -> None:
        """Wait for all worker tasks until cancelled or stopped."""
        if self.tasks:
            await asyncio.gather(*self.tasks, return_exceptions=True)

    async def stop(self) -> None:
        """Gracefully cancel worker tasks and close Redis connections."""
        self.stop_event.set()
        for task in self.tasks:
            task.cancel()
        if self.tasks:
            await asyncio.gather(*self.tasks, return_exceptions=True)
        self.tasks.clear()
        if self.bus is not None:
            await self.bus.close()
            self.bus = None
        logger.info("Stopped multi-agent workers cleanly.")


async def run_workers_forever() -> None:
    """Standalone CLI entrypoint for `python -m agents.worker`."""
    runner = AgentWorkerRunner(settings=get_settings())
    started = await runner.start()
    if not started:
        raise SystemExit(1)

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, runner.stop_event.set)
        except NotImplementedError:
            pass

    try:
        await runner.wait()
    except asyncio.CancelledError:
        pass
    finally:
        await runner.stop()


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    try:
        asyncio.run(run_workers_forever())
    except KeyboardInterrupt:
        pass
