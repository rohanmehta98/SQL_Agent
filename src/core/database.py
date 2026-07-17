import pathlib
import requests
from langchain_community.utilities import SQLDatabase
from src.core.config import DATABASE_URI

def get_database() -> SQLDatabase:
    """Connect to the database. Downloads Chinook if SQLite and not exists."""
    
    # If the user is using the default SQLite Chinook database
    if DATABASE_URI.startswith("sqlite:///Chinook.db"):
        url = "https://storage.googleapis.com/benchmarks-artifacts/chinook/Chinook.db"
        local_path = pathlib.Path("Chinook.db")

        if not local_path.exists():
            print("Downloading Chinook database...")
            response = requests.get(url)
            if response.status_code == 200:
                local_path.write_bytes(response.content)
                print(f"✓ Database downloaded and saved as {local_path}")
            else:
                raise RuntimeError(f"Failed to download database. Status code: {response.status_code}")

    db = SQLDatabase.from_uri(DATABASE_URI)
    return db
