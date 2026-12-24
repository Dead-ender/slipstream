"""python -m slipstream [doctor|run]"""

import argparse
import asyncio
from pathlib import Path

from websockets.exceptions import WebSocketException

from .agent import Agent
from .client import make_client
from .config import Config
from .helper import Helper, HelperGone
from .metrics import Trace
from .model import StreamInterrupted


async def doctor(cfg: Config, apps: list[str]) -> bool:
    """Check the API key and the macOS permissions. Makes no billable request."""
    results: dict[str, bool] = {}
    client = make_client(cfg)
    try:
        await client.connect()
        results["Model connection"] = True
    except (OSError, StreamInterrupted, WebSocketException):
        results["Model connection"] = False
    finally:
        await client.close()

    helper = Helper()
    permissions = asyncio.get_running_loop().create_future()

    def receive(message: dict, payload: bytes) -> None:
        if message["type"] == "permissions" and not permissions.done():
            permissions.set_result({k: v for k, v in message.items() if k not in ("type", "size")})

    helper.on_message = receive
    reading = None
    try:
        await helper.launch(tuple(apps))
        reading = asyncio.create_task(helper.run())
        print("Answer any permission prompts that macOS shows...")
        async with asyncio.timeout(120):
            results |= await permissions
    except TimeoutError:
        results["Permission prompts answered"] = False
    finally:
        if reading:
            reading.cancel()
        await helper.close()

    for name, ok in results.items():
        print(f"{'OK     ' if ok else 'MISSING'}  {name}")
    if not all(results.values()):
        print("\nIn System Settings > Privacy & Security, add Slipstream under Screen Recording and")
        print("under System & App Protection Override (Accessibility before macOS 27.3). There,")
        print("Choose Apps is enough: pick the apps it should control. Then run doctor again.")
    return all(results.values())


async def run(cfg: Config, trace_file: Path | None) -> None:
    helper = Helper()
    agent = Agent(cfg, helper, make_client(cfg), Trace(trace_file))
    try:
        await helper.launch()
        print("Hold Control+Option+S and speak. Esc stops the agent. Ctrl-C quits.")
        await agent.run()
    finally:
        await helper.close()


def main() -> None:
    parser = argparse.ArgumentParser(prog="slipstream")
    parser.add_argument("command", choices=["doctor", "run"])
    parser.add_argument("--trace", type=Path, help="append timing events, including your words, to this file")
    parser.add_argument("--app", action="append", help="doctor: bundle id of an app to control; repeatable")
    args = parser.parse_args()
    args.app = args.app or ["com.google.Chrome"]
    cfg = Config.load()
    try:
        if args.command == "doctor":
            raise SystemExit(0 if asyncio.run(doctor(cfg, args.app)) else 1)
        asyncio.run(run(cfg, args.trace))
    except HelperGone as e:
        raise SystemExit(str(e)) from None
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
