# SQL Agent Project

A robust, production-ready LangGraph and Gemini-based SQL Agent. It supports querying an SQLite database (Chinook by default) but is structured to easily integrate with SAP or other databases in the future (e.g., via Model Context Protocol - MCP).

## Structure

```
sql-agent/
│
├── src/
│   ├── core/                  # Core application logic
│   │   ├── config.py          # Configuration and environment variables
│   │   ├── llm.py             # LLM initialization
│   │   └── database.py        # Database connection logic
│   │
│   ├── agent/                 # LangGraph Agent logic
│   │   ├── state.py           # State definition
│   │   ├── tools.py           # Custom tools
│   │   ├── nodes.py           # Graph nodes
│   │   └── graph.py           # Graph compilation and execution
│   │
│   └── web/                   # Web interface (Flask)
│       └── app.py             # App factory
│
├── templates/                 # HTML templates
├── requirements.txt           # Dependencies
├── .env                       # Environment variables
└── run.py                     # Entry point to run the application
```

## Setup

1. Create a virtual environment:
   ```bash
   python -m venv venv
   ```

2. Activate the virtual environment:
   - **On Windows (PowerShell):**
     ```powershell
     venv\Scripts\activate
     ```
   - **On macOS/Linux:**
     ```bash
     source venv/bin/activate
     ```

2. Install dependencies:
   ```bash
   pip install -r requirements.txt
   ```

3. Configure environment variables:
   Ensure you have a `.env` file in the root with your API keys:
   ```env
   GEMINI_API_KEY=your_gemini_api_key
   # Optional: DATABASE_URI=sqlite:///Chinook.db
   ```

## Running the Application

You can run the application either in Web Mode or CLI Mode.

### Web Mode
Run the web server:
```bash
python run.py
```
Open `http://localhost:5000` in your browser.

### CLI Mode
Run a query from the terminal:
```bash
python run.py --cli --query "Which genre on average has the longest tracks?"
```

## Future Extensibility
This project is structured for enterprise scale. 
- **Database Adapters**: Modify `src/core/database.py` and `DATABASE_URI` to connect to SAP, PostgreSQL, or other SQL databases.
- **Model Context Protocol (MCP)**: Future MCP integrations can be added as custom tools in `src/agent/tools.py` and registered within `src/agent/nodes.py`.
