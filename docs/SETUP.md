# Setup Guide

## 1. Prerequisites

- Git and a GitHub account (optionally the GitHub CLI, `gh`)
- Docker Desktop (includes Compose)
- Python 3.12 (the agent will mostly run things in Docker, but local Python helps for tests and tooling)
- Antigravity IDE (signed in with your Google account)

## 2. Create the project and GitHub repo

```bash
mkdir shortlink && cd shortlink
# copy the doc pack contents here first
git init -b main
git add .
git commit -m "docs: add PRD, architecture, rules and milestones"

# create the remote repo (private recommended) and push
gh repo create shortlink --private --source=. --remote=origin --push
# or: create an empty repo on github.com, then
# git remote add origin git@github.com:<you>/shortlink.git && git push -u origin main
```

**Branch workflow**
- `main` is always working. Protect it in GitHub: Settings → Branches → require pull request.
- One branch per milestone: `git switch -c m0-scaffolding`.
- Commit after each green step; open a PR, review the diff, then merge.
- Tag each finished milestone: `git tag m0-done && git push --tags` (an easy revert point if the agent breaks something).

**Undo a bad agent edit:** `git restore <file>` (single file), `git restore .` (all uncommitted changes), or `git revert <commit>`.

## 3. Secrets and environment variables

```bash
cp .env.example .env
```

Generate strong values:

```bash
python -c "import secrets; print(secrets.token_urlsafe(48))"   # SECRET_KEY
python -c "import secrets; print(secrets.token_urlsafe(32))"   # IP_HASH_SALT
```

| Variable | Purpose | Where it lives |
|----------|---------|----------------|
| `SECRET_KEY` | Signs session JWTs | `.env` locally; secret manager in production |
| `IP_HASH_SALT` | Salt for visitor IP hashing | same |
| `POSTGRES_PASSWORD` / `DATABASE_URL` | DB credentials | same |
| `REDIS_URL` | Redis connection | same |
| `SAFE_BROWSING_API_KEY` | Optional malicious-link check | same (leave empty to skip) |
| `BASE_URL` | Used to build short URLs and block self-links | `.env` |

Rules:
- `.env` is git-ignored. Only `.env.example` (placeholders) is committed.
- Never paste real secrets into prompts or chat with the agent.
- Run `git log -p | grep -i secret` occasionally, and if a secret leaks, **rotate it**, since deleting the commit isn't enough.
- GitHub Actions secrets (M9): Settings → Secrets and variables → Actions.

**Getting a Safe Browsing key (optional):** Google Cloud Console → create project → enable *Safe Browsing API* → Credentials → API key → restrict it to that API.

## 4. Start the infrastructure

```bash
docker compose up -d postgres redis
docker compose ps          # both should be "healthy"
```

## 5. Configure Antigravity

1. Open the `shortlink` folder as the workspace.
2. Rules: the file `.agent/rules/global-rules.md` is the workspace rules location. Confirm it appears in Antigravity's customization/rules panel. If your version expects a different location, add the same content there (for always-on personal rules across projects, use the global rules file in your Antigravity settings).
3. Use **Planning mode** for each milestone so the agent proposes a plan before coding.
4. Set terminal command permissions to **request review** (not auto-run) at least until you trust the workflow, especially for anything destructive.
5. Start a **new conversation per milestone** to keep context clean, and begin each with the milestone prompt from `docs/MILESTONES.md`.

## 6. First run checklist

- [ ] `.env` created from `.env.example`
- [ ] Postgres and Redis healthy
- [ ] Repo pushed to GitHub, `main` protected
- [ ] Rules visible to the agent
- [ ] Branch `m0-scaffolding` created
- [ ] M0 prompt pasted, plan reviewed
