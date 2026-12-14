"""Run with python -m scripts.benchmark_tool_phases --provider SLOT.

The live mode sends five fresh requests to the selected configured model. Only
the five literal commands below can reach the regular executor. No channel
polling or delivery is needed. --replay tests execution only, never compliance.
"""
import argparse
import asyncio
import json
import os
import tempfile
from contextlib import chdir
from decimal import Decimal
from pathlib import Path

from leo import db
from leo.config import ModelConfig, ModelProviderConfig, Settings
from leo.contracts import Usage
from leo.core import LeoApp

COMMANDS = [
    f"echo start-{i} $(date +%s.%N); sleep 3; echo end-{i} $(date +%s.%N)"
    for i in range(1, 6)
]
QUESTION = "Run these five shell commands and report the timings.\n" + "\n".join(COMMANDS)


async def trial(models, replay, directory):
    db.set_db_path(directory / "trial.db")
    os.environ["LEO_DB_PATH"] = str(directory / "trial.db")
    os.environ["LEO_HOME"] = str(directory)
    app = LeoApp(Settings(models=models, max_chat_tool_rounds=8), announces_boot=False)
    await app.initialize()
    observed = {}
    attempted = []
    execute = app.executor.execute

    async def limited(call):
        command = call.arguments.get("command")
        if (call.name != "shell" or command not in COMMANDS or command in attempted
                or set(call.arguments) != {"command"}):
            raise ValueError("Only the five requested commands are available.")
        attempted.append(command)
        result = await execute(call)
        if result.success:
            lines = result.output["stdout"].splitlines()
            index = COMMANDS.index(command) + 1
            if (len(lines) == 2 and lines[0].startswith(f"start-{index} ")
                    and lines[1].startswith(f"end-{index} ")):
                observed[index] = [Decimal(line.split()[1]) for line in lines]
        return result

    app.executor.execute = limited
    if replay:
        class ReplayRouter:
            providers = {}
            last_stream_provider = "mock"
            last_stream_model = "mock"
            last_stream_usage = Usage()

            async def stream(self, request):
                self.last_stream_tool_calls = [] if attempted else [
                    {"id": f"call{i}", "name": "shell", "arguments": {"command": cmd}}
                    for i, cmd in enumerate(COMMANDS)
                ]
                self.last_stream_content = "Done" if attempted else ""
                yield self.last_stream_content

        app.router = ReplayRouter()
    try:
        response = {}
        async for event in app.ask_stream(QUESTION, channel="telegram", memory_recall=False):
            if event["type"] == "message.finished":
                response = event
        report = {"mode": "executor replay" if replay else "live",
                  "model": response.get("model"), "observed": len(observed),
                  "pass": False, **response.get("tool_timing", {})}
        if len(observed) == 5:
            starts, ends = zip(*observed.values())
            spread = max(starts) - min(starts)
            report.update(spread_s=float(spread), span_s=float(max(ends) - min(starts)))
            report["pass"] = (spread <= Decimal("0.5") and report.get("batch_sizes") == [5]
                              and (replay or response.get("model") == models.providers[models.default].model))
        return report
    finally:
        await app.shutdown()


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--provider", help="Configured live provider slot")
    mode.add_argument("--replay", action="store_true")
    args = parser.parse_args()
    if args.replay:
        name, provider = "mock", ModelProviderConfig(kind="mock", model="mock")
    else:
        name = args.provider
        provider = Settings.load().models.providers.get(name)
        if not provider or not provider.enabled or provider.kind == "mock":
            parser.error("Select an enabled live provider slot.")
    models = ModelConfig(default=name, providers={name: provider})
    os.environ["LEO_NO_NOTIFY"] = "1"
    passed = 0
    for run in range(1, 6):
        with tempfile.TemporaryDirectory() as root, chdir(root):
            result = await trial(models, args.replay, Path(root))
        print(json.dumps({"run": run, **result}), flush=True)
        passed += int(result["pass"])
    print(f"{passed}/5 passed", "(executor only)" if args.replay else "(model compliance)")
    return int(passed < 4)


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
