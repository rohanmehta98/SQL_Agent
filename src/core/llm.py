from langchain.chat_models import init_chat_model
import os

def init_model(model_name="gemini-2.5-flash", provider="google_genai"):
    """Initialize the Language Model."""
    return init_chat_model(model_name, model_provider=provider)
