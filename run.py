import argparse
import os
import sys

# Add the root directory to Python path to allow running as module
sys.path.insert(0, os.path.abspath(os.path.dirname(__file__)))

from src.web.app import create_app


def main():
    parser = argparse.ArgumentParser(description="SQL Agent Runner")
    parser.add_argument("--cli", action="store_true", help="Run in CLI mode")
    parser.add_argument("--file", type=str, help="Path to an .xlsx/.xls/.csv file (CLI mode)")
    parser.add_argument("--query", type=str, help="Question to ask in CLI mode")
    args = parser.parse_args()

    if args.cli:
        if not args.file:
            parser.error("--file is required in CLI mode (path to an .xlsx/.xls/.csv file)")
        if not args.query:
            parser.error("--query is required in CLI mode")

        # Import here so web mode doesn't pull in the ingestion stack.
        from langchain_community.utilities import SQLDatabase
        from src.core.ingest import ingest_bytes
        from src.agent.graph import build_agent, run_agent

        with open(args.file, "rb") as fh:
            data = fh.read()

        engine, base, tables, _profile = ingest_bytes(data, os.path.basename(args.file))
        print(f"\nLoaded {os.path.basename(args.file)}: {tables}")
        print(f"Question: {args.query}\n")
        try:
            agent = build_agent(SQLDatabase(engine))
            answer = run_agent(agent, args.query, thread_id="cli_thread")
            print("Answer:\n", answer)
        finally:
            engine.dispose()
            base.close()
    else:
        app = create_app()
        app.run(host="0.0.0.0", port=5000, debug=True)


if __name__ == "__main__":
    main()
