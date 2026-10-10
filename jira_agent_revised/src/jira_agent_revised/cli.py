from __future__ import annotations

import argparse
import json
import sys

from .agent import JiraAgentApp
from .schemas import VerificationMode


def parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Jira RAG v5.4")
    parser.add_argument("--thread-id", default="jira-session")
    parser.add_argument(
        "--verification-mode",
        choices=["adaptive", "strict", "none"],
        default="adaptive",
    )
    parser.add_argument("--query", default=None)
    parser.add_argument("--debug", action="store_true")
    return parser


def run_one(
    app: JiraAgentApp,
    query: str,
    *,
    thread_id: str,
    verification_mode: VerificationMode,
    debug: bool,
) -> None:
    for event in app.stream(
        query,
        thread_id=thread_id,
        verification_mode=verification_mode,
        debug=debug,
    ):
        event_type = event.get("type")
        if event_type == "token":
            print(str(event.get("text", "")), end="", flush=True)
        elif debug and event_type in {"debug", "update"}:
            print(
                "\n[DEBUG] "
                + json.dumps(
                    event.get("event"),
                    ensure_ascii=False,
                    default=str,
                )[:12000],
                file=sys.stderr,
                flush=True,
            )
    print(flush=True)


def main() -> None:
    args = parser().parse_args()
    app = JiraAgentApp()

    try:
        if args.query:
            run_one(
                app,
                args.query,
                thread_id=args.thread_id,
                verification_mode=args.verification_mode,
                debug=args.debug,
            )
            return

        print(
            f"Jira RAG v5.4 | thread={args.thread_id} | "
            f"verification={args.verification_mode}\n"
            "Ctrl+C/Ctrl+D to exit."
        )

        while True:
            try:
                query = input("\nYou> ").strip()
            except (EOFError, KeyboardInterrupt):
                print()
                break

            if not query:
                continue

            print("Assistant> ", end="", flush=True)
            run_one(
                app,
                query,
                thread_id=args.thread_id,
                verification_mode=args.verification_mode,
                debug=args.debug,
            )
    finally:
        app.close()


if __name__ == "__main__":
    main()
