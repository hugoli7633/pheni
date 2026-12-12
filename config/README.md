# config/

Non-secret, public configuration tables. Secrets and endpoints come from
environment variables (see `.env.example`).

Loaders: `categories.yaml` (app/task/categories.py), `limits.yaml`
(app/guard/limits.py, env-overridable). `announcements.yaml`: P2 (later).
