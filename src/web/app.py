from flask import Flask, render_template, request
from src.agent.graph import run_question
import os

def create_app():
    # Set template folder explicitly to the top-level templates directory
    template_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), '../../templates'))
    app = Flask(__name__, template_folder=template_dir)

    SAMPLE_QUESTIONS = [
        "What is the average track length by genre?",
        "Which artist has the most albums?",
        "How many invoices were created in 2010?",
        "What are the top 5 selling tracks?",
        "Which genre has the highest total sales?",
    ]

    @app.route("/", methods=["GET", "POST"])
    def index():
        question = ""
        answer = None
        error = None

        if request.method == "POST":
            question = request.form.get("question", "").strip()
            if not question:
                error = "Please enter a question in plain English."
            else:
                try:
                    import markdown
                    raw_answer = run_question(question)
                    answer = markdown.markdown(raw_answer, extensions=['tables', 'fenced_code'])
                except Exception as exc:
                    error = f"Error: {exc}"

        return render_template(
            "index.html",
            question=question,
            answer=answer,
            error=error,
            sample_questions=SAMPLE_QUESTIONS,
        )

    return app
