"""Drive the governed browser with any OpenAI-compatible LLM endpoint.

Works with hosted OpenAI-compatible APIs, vLLM, LM Studio, llama.cpp server and
Ollama's OpenAI compatibility endpoint. The model only proposes steps; the
runtime still requires human approval for clicks/submits, verifies
post-conditions and stops on challenges. No API key is ever printed or passed
to the browser.

Example (local Ollama - no key needed):

    export WEBLENS_BROWSER_AGENT_ENABLED=true
    export WEBLENS_LLM_BASE_URL=http://127.0.0.1:11434/v1
    export WEBLENS_LLM_MODEL=qwen2.5:7b
    python examples/provider_openai.py https://example.com "Summarize the page"

Hosted endpoint:

    export WEBLENS_LLM_BASE_URL=https://api.example.com/v1
    export WEBLENS_LLM_MODEL=your-model
    export WEBLENS_LLM_API_KEY=...   # keep out of shell history/repo
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json

from weblens.browser.decision import run_decision_loop
from weblens.browser.providers import OpenAICompatibleProvider
from weblens.browser.runtime import BrowserRuntime
from weblens.config import Settings


async def run(url: str, goal: str, *, max_decisions: int) -> dict[str, object]:
    settings = Settings()
    if not settings.browser_agent_enabled:
        raise SystemExit("Set WEBLENS_BROWSER_AGENT_ENABLED=true before running this example.")
    runtime = BrowserRuntime(settings)
    provider = OpenAICompatibleProvider.from_env("WEBLENS_LLM_")
    created = await runtime.create_session("local-example", allowed_domains=[])
    try:
        await runtime.navigate("local-example", created["session_id"], created["lease"], url)
        return await run_decision_loop(
            runtime,
            "local-example",
            created["session_id"],
            created["lease"],
            goal,
            provider,
            max_decisions=max_decisions,
            close_on_finish=True,
        )
    finally:
        await provider.aclose()
        with contextlib.suppress(Exception):
            await runtime.shutdown()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("url", help="starting URL")
    parser.add_argument("goal", help="task for the model to propose steps toward")
    parser.add_argument("--max-decisions", type=int, default=10)
    args = parser.parse_args()
    result = asyncio.run(run(args.url, args.goal, max_decisions=args.max_decisions))
    print(json.dumps(result, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
