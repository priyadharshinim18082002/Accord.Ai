# Accord.ai

AI-mediated dispute resolution for two people.

## Run
```
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env      # add your ANTHROPIC_API_KEY
uvicorn main:app --reload
```
Open http://localhost:8000. In dev mode the invite links are shown on screen and printed in the console.

## Flow
1. Party A creates a case with both emails. Each person gets a personal, expiring link.
2. Party B sees a consent screen and can join or decline.
3. Private phase: each person chats alone with the mediator (not visible to the other).
4. When both press "ready", the joint session opens with a shared chat.
5. Either person can request a summary; the case closes when both accept it, or when anyone leaves.
6. Either person can delete the whole case and all messages.

## Before production
- Set DEV_MODE=false, use HTTPS, and set BASE_URL to your domain.
- Use Postgres instead of SQLite, and a shared store (Redis) for rate limiting.
- Add a privacy policy and retention rules; consider encrypting messages at rest.
- Replace 3s polling with WebSockets if you want instant updates.
