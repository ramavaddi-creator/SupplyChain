import os
import sys

# the backend modules import each other by plain name (cd backend && uvicorn app:app)
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "backend"))
