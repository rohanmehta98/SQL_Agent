from langchain.chat_models import init_chat_model

# Importing config runs load_dotenv() and validates GEMINI_API_KEY is present,
# which the Gemini client reads from the environment. This import is what makes
# the .env file take effect.
from src.core import config  # noqa: F401


def init_model(model_name="gemini-2.5-flash", provider="google_genai"):
    """Initialize the Language Model."""
    return init_chat_model(model_name, model_provider=provider)
