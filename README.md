# ShortLink — URL Shortener

A scalable URL shortener built with **FastAPI + PostgreSQL + Redis**, with a web UI, login, and a per-user dashboard.
Designed for ~1M new URLs/day and ~100M redirects/day (100:1 read:write).

## How to use this doc pack with Antigravity

1. Create an empty folder `shortlink/` and copy everything from this pack into it (keep the structure, including the hidden `.agent/` folder).
2. Follow `docs/SETUP.md` (GitHub, Docker, secrets, Antigravity).
3. Open the folder in Antigravity as your workspace.
4. Open `docs/MILESTONES.md` and paste the prompt for **M0**. Review, test, commit. Then M1, M2, and so on, one milestone per agent session.

## Project layout

```
shortlink/
├── README.md
├── .gitignore
├── .env.example               # copy to .env (never commit .env)
├── docker-compose.yml         # Postgres + Redis (+ app later)
├── .agent/
│   └── rules/
│       └── global-rules.md   # always-on rules for the coding agent
└── docs/
    ├── PRD.md                 # what and why, features, tech per function
    ├── ARCHITECTURE.md        # capacity estimates, design, schema, API
    ├── WIREFRAMES.md          # UI wireframes (ASCII)
    ├── MILESTONES.md          # phased build plan + agent prompts
    ├── SETUP.md               # GitHub, env, secrets, Antigravity setup
    └── REVIEW_AND_TESTING.md  # how to review agent output and test
```

## Reading order (for you and for the agent)

`PRD.md` → `ARCHITECTURE.md` → `WIREFRAMES.md` → `MILESTONES.md`
