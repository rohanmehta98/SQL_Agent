import argparse
import sys
import os

# Add the root directory to Python path to allow running as module
sys.path.insert(0, os.path.abspath(os.path.dirname(__file__)))

from src.web.app import create_app
from src.agent.graph import run_question

def main():
    parser = argparse.ArgumentParser(description="SQL Agent Runner")
    parser.add_argument("--cli", action="store_true", help="Run in CLI mode")
    parser.add_argument("--query", type=str, help="Question to ask in CLI mode")
    args = parser.parse_args()

    if args.cli:
        question = args.query or "Which genre on average has the longest tracks?"
        print(f"\nQuestion: {question}\n")
        answer = run_question(question, thread_id="cli_thread")
        print("\nAnswer:", answer)
    else:
        app = create_app()
        app.run(host="0.0.0.0", port=5000, debug=True)

if __name__ == "__main__":
    main()
