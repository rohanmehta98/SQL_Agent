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
    jsonify,
    Response,
    stream_with_context,
)
from werkzeug.utils import secure_filename
from langchain_community.utilities import SQLDatabase

from src.agent.graph import build_agent, run_agent
from src.agent.pipeline import analyze_events
from src.core.ingest import ingest_bytes, ALLOWED_EXTENSIONS
from src.core.store import dataset_store

MAX_CONTENT_LENGTH = 25 * 1024 * 1024  # 25 MB upload cap


def _dataset_samples(tables, profile):
    """Question suggestions tailored to the uploaded dataset.

    Uses the data profile to propose analytical questions (trends, breakdowns,
    forecasts) that show off the analyst — not just row counts.
    """
    if not tables:
        return []
    first = next(iter(tables))
    tprof = (profile or {}).get("tables", {}).get(first, {})
    date_cols = tprof.get("date_columns") or []
    num_cols = tprof.get("numeric_columns") or []
    cat_cols = tprof.get("categorical_columns") or []

    samples = []
    if num_cols and cat_cols:
        samples.append(f"What is total {num_cols[0]} by {cat_cols[0]}?")
    if num_cols and date_cols:
        samples.append(f"Show {num_cols[0]} over time and forecast the next few periods.")
    if cat_cols:
        samples.append(f"Which {cat_cols[0]} performs best, and what stands out?")
    if num_cols:
        samples.append(f"Summarize {num_cols[0]} and highlight anything unusual.")
    # Always-useful fallbacks.
    samples.append(f"Give me an overview of the {first} data.")
    # De-dupe while preserving order, cap at 4.
    seen, out = set(), []
    for s in samples:
        if s not in seen:
            seen.add(s)
            out.append(s)
    return out[:4]


def create_app():
    root = os.path.abspath(os.path.join(os.path.dirname(__file__), "../.."))
    app = Flask(
        __name__,
        template_folder=os.path.join(root, "templates"),
        static_folder=os.path.join(root, "static"),
    )
    app.secret_key = os.getenv("FLASK_SECRET", "dev-secret-change-me")
    app.config["MAX_CONTENT_LENGTH"] = MAX_CONTENT_LENGTH

    def _sid():
        if "sid" not in session:
            session["sid"] = uuid.uuid4().hex
        return session["sid"]

    def _thread_id():
        """Per-conversation thread id.

        The LangGraph agent's checkpointer keys memory by thread id, so keeping a
        stable id across questions is what gives follow-ups ("now break that down
        by region") their context. Bumping the conversation counter (on reset or a
        new upload) starts a fresh, empty conversation.
        """
        return f"{_sid()}-{session.get('conv', 0)}"

    @app.route("/", methods=["GET", "POST"])
    def index():
        sid = _sid()
        entry = dataset_store.get(sid)
        has_dataset = entry is not None
        dataset_name = entry.name if entry else None
        tables = entry.tables if entry else {}
        profile = entry.profile if entry else {}

        question = ""
        answer = None
        error = None

        # Non-JS fallback: synchronous ask + full-page render (plain answer only).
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
            sample_questions=_dataset_samples(tables, profile),
            has_dataset=has_dataset,
            dataset_name=dataset_name,
            tables=tables,
            profile=profile,
        )

    @app.route("/reset", methods=["POST"])
    def reset():
        """Start a fresh conversation (drop follow-up context) without re-uploading."""
        session["conv"] = session.get("conv", 0) + 1
        return jsonify({"ok": True})

    @app.route("/ask", methods=["POST"])
    def ask():
        """Stream the analyst's trace + a structured result payload as NDJSON."""
        sid = _sid()
        thread_id = _thread_id()
        question = (request.form.get("question") or "").strip()
        # Recent questions from the same conversation, for narrative coherence.
        try:
            history = json.loads(request.form.get("history") or "[]")
            if not isinstance(history, list):
                history = []
        except Exception:
            history = []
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
            entry.begin()
            try:
                for event in analyze_events(entry, question, thread_id=thread_id, history=history):
                    if event.get("type") == "result":
                        payload = event.get("payload", {})
                        # Render the analyst's Markdown narrative to HTML server-side.
                        payload["narrative_html"] = markdown.markdown(
                            payload.get("narrative", "") or "",
                            extensions=["tables", "fenced_code"],
                        )
                        yield json.dumps({"type": "result", "payload": payload}) + "\n"
                    else:
                        yield json.dumps(event) + "\n"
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
            engine, base, tables, profile = ingest_bytes(data, filename)
        except Exception as exc:
            flash(f"Could not read the file: {exc}")
            return redirect(url_for("index"))

        agent = build_agent(SQLDatabase(engine))
        dataset_store.create(
            sid, engine=engine, base=base, tables=tables, name=filename,
            agent=agent, profile=profile,
        )
        # New dataset -> fresh conversation context.
        session["conv"] = session.get("conv", 0) + 1

        total_rows = sum(tables.values())
        health = profile.get("health_label", "")
        flash(
            f"Loaded '{filename}' — {len(tables)} table(s), {total_rows} row(s). "
            f"Data health: {health}. Held in memory only. Ask a question below."
        )
        return redirect(url_for("index"))

    @app.route("/clear", methods=["POST"])
    def clear():
        sid = _sid()
        dataset_store.remove(sid)
        flash("Dataset cleared from memory. Upload a file to start again.")
        return redirect(url_for("index"))

    return app
