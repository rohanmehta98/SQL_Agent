import json
import os
import pathlib
import uuid

from flask import (
    Flask,
    render_template,
    request,
    redirect,
    url_for,
    session,
    flash,
    Response,
    stream_with_context,
)
from werkzeug.utils import secure_filename
from langchain_community.utilities import SQLDatabase

from src.agent.graph import build_agent, run_agent, stream_agent_events
from src.core.ingest import ingest_bytes, ALLOWED_EXTENSIONS
from src.core.store import dataset_store

MAX_CONTENT_LENGTH = 25 * 1024 * 1024  # 25 MB upload cap


def _dataset_samples(tables):
    """Question suggestions derived from the uploaded dataset's tables."""
    if not tables:
        return []
    first = next(iter(tables))
    return [
        f"How many rows are in {first}?",
        f"Show the first 5 rows of {first}.",
        f"What columns does {first} have?",
        f"Summarize the data in {first}.",
    ]


def create_app():
    template_dir = os.path.abspath(
        os.path.join(os.path.dirname(__file__), "../../templates")
    )
    app = Flask(__name__, template_folder=template_dir)
    app.secret_key = os.getenv("FLASK_SECRET", "dev-secret-change-me")
    app.config["MAX_CONTENT_LENGTH"] = MAX_CONTENT_LENGTH

    def _sid():
        if "sid" not in session:
            session["sid"] = uuid.uuid4().hex
        return session["sid"]

    @app.route("/", methods=["GET", "POST"])
    def index():
        sid = _sid()
        entry = dataset_store.get(sid)
        has_dataset = entry is not None
        dataset_name = entry.name if entry else None
        tables = entry.tables if entry else {}

        question = ""
        answer = None
        error = None

        # Non-JS fallback: synchronous ask + full-page render.
        if request.method == "POST":
            question = request.form.get("question", "").strip()
            if not has_dataset:
                error = "Please upload an Excel or CSV file first."
            elif not question:
                error = "Please enter a question in plain English."
            else:
                try:
                    import markdown

                    entry.begin()
                    try:
                        raw_answer = run_agent(entry.agent, question, thread_id=sid)
                    finally:
                        entry.end()
                    answer = markdown.markdown(
                        raw_answer, extensions=["tables", "fenced_code"]
                    )
                except Exception as exc:
                    error = f"Error: {exc}"

        return render_template(
            "index.html",
            question=question,
            answer=answer,
            error=error,
            sample_questions=_dataset_samples(tables),
            has_dataset=has_dataset,
            dataset_name=dataset_name,
            tables=tables,
        )

    @app.route("/ask", methods=["POST"])
    def ask():
        """Stream the agent's thinking trace + final answer as NDJSON."""
        sid = _sid()
        question = (request.form.get("question") or "").strip()
        entry = dataset_store.get(sid)

        def generate():
            if entry is None:
                yield json.dumps({
                    "type": "error",
                    "message": "Please upload an Excel or CSV file first.",
                }) + "\n"
                return
            if not question:
                yield json.dumps({"type": "error", "message": "Please enter a question."}) + "\n"
                return
            import markdown

            # Mark the query in-flight so the janitor won't evict mid-stream.
            # Concurrent queries are safe (per-thread cursors), so no serialization.
            entry.begin()
            try:
                final_markdown = ""
                for event in stream_agent_events(entry.agent, question, thread_id=sid):
                    if event["type"] == "final":
                        final_markdown = event.get("markdown", "")
                        html = markdown.markdown(
                            final_markdown, extensions=["tables", "fenced_code"]
                        )
                        yield json.dumps({"type": "final", "html": html}) + "\n"
                    else:
                        yield json.dumps(event) + "\n"
                yield json.dumps({"type": "done"}) + "\n"
            except Exception as exc:
                yield json.dumps({"type": "error", "message": str(exc)}) + "\n"
            finally:
                entry.end()

        return Response(
            stream_with_context(generate()),
            mimetype="application/x-ndjson",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.route("/upload", methods=["POST"])
    def upload():
        sid = _sid()
        file = request.files.get("file")
        if file is None or not file.filename:
            flash("No file selected. Choose an .xlsx, .xls, or .csv file.")
            return redirect(url_for("index"))

        filename = secure_filename(file.filename) or "upload"
        ext = pathlib.Path(filename).suffix.lower()
        if ext not in ALLOWED_EXTENSIONS:
            flash(f"Unsupported file type '{ext}'. Upload .xlsx, .xls, or .csv.")
            return redirect(url_for("index"))

        # Read straight into memory -- never touches disk.
        data = file.read()
        try:
            engine, base, tables = ingest_bytes(data, filename)
        except Exception as exc:
            flash(f"Could not read the file: {exc}")
            return redirect(url_for("index"))

        agent = build_agent(SQLDatabase(engine))
        dataset_store.create(
            sid, engine=engine, base=base, tables=tables, name=filename, agent=agent
        )

        total_rows = sum(tables.values())
        flash(
            f"Loaded '{filename}' — {len(tables)} table(s), {total_rows} row(s), "
            "held in memory only. Ask a question below."
        )
        return redirect(url_for("index"))

    @app.route("/clear", methods=["POST"])
    def clear():
        sid = _sid()
        dataset_store.remove(sid)
        flash("Dataset cleared from memory. Upload a file to start again.")
        return redirect(url_for("index"))

    return app
