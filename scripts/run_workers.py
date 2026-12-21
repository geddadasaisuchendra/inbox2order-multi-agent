"""Launch all Redis Pub-Sub + LangGraph subscriber workers as a standalone process."""

import asyncio
import logging
from pathlib import Path
import sys

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from agents.worker import run_workers_forever

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)

if __name__ == "__main__":
    try:
        asyncio.run(run_workers_forever())
    except KeyboardInterrupt:
        pass
