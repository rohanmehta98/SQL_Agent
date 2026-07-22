web: gunicorn --workers 1 --threads 8 --timeout 300 --pythonpath . --bind 0.0.0.0:$PORT "src.web.app:create_app()"
