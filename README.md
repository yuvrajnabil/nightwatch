# Night Watch
FastAPI service for the RUET CSE Fest 2K27 AI Hackathon preliminary.
- `main.py`: HTTP, per-night ordering, duplicates, gap timeout
- `engine.py`: validation, features, rule evaluation, money pipeline
- `compiler.py`: English rule -> exact rule (LLM, checked, with a small fallback parser)
- `test_all.py`: Night 0 and edge cases; `check_llm.py`: rule translation check

Run locally:

    pip install -r requirements.txt
    cp .env.example .env            # fill in the key
    set -a; . ./.env; set +a
    uvicorn main:app --port 8000 --workers 1
    python check_llm.py && python test_all.py

Deploy with the Dockerfile. Set GROQ_API_KEY as an environment variable.
Exactly one instance and one worker: state is in memory.
