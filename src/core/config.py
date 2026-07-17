import os
from dotenv import load_dotenv

load_dotenv()

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")

if not GEMINI_API_KEY:
    raise RuntimeError("GEMINI_API_KEY not found. Create a .env file with GEMINI_API_KEY=your_key")

# For future MCP extension, we can add database URI configs here.
DATABASE_URI = os.getenv("DATABASE_URI", "sqlite:///Chinook.db")
