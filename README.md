# Smart Planner 🎓

> An intelligent, full-stack student productivity suite featuring natural language task shortcuts, automated study scheduling via Terra AI, custom focus sessions, and bidirectional Google Calendar integration. Built for the Congressional App Challenge.

---

## 🌐 Live Application
Access the production application: [smart-planner-wmjd.onrender.com](http://smart-planner-wmjd.onrender.com)

---

## 📸 Overview

Managing academic deadlines, extra-curriculars, and study schedules can quickly overwhelm students. **Smart Planner** bridges this gap by combining fast task capturing with an AI assistant (**Terra AI**) that transforms multi-day assignment goals into structured, realistic study blocks.

---

## ✨ Key Features

- **⚡ Fast Task Entry & Shortcuts**: Enter tasks using natural language shortcuts (e.g., `p1 tomorrow` for high-priority tasks due the next day).
- **🤖 Terra AI Assistant**: Multi-turn conversational planning assistant powered by OpenAI (`gpt-6-luna`) that breaks down complex homework assignments and proposes schedule blocks.
- **⏱️ Focus Mode & Soundscapes**: Built-in Pomodoro, Deep Work, and Exam Crunch focus timers with persistent state restoration across browser reloads.
- **📅 Google Calendar Sync**: OAuth 2.0 integration to sync focus blocks and deadlines directly with Google Calendar.
- **🎮 Gamification & Achievements**: Dynamic achievement tracking for study streaks, session counts, and focus time milestones.
- **🧠 Syllabix Intelligence v2**:
  - **Rebalance** re-plans study blocks with Monte Carlo Tree Search (UCT). It respects prerequisites, working hours, all-day busy events, hidden calendars and buffer gaps, and never moves your own events. It returns a recommended plan plus "Balanced Pacing" and "Front-Loaded Before Exams" alternatives, with per-day load and risk.
  - **Syllabus ingest** reads a PDF or pasted text with OpenAI Structured Outputs. It resolves dates like "due Friday" or "Week 3" against your semester start, and builds a prerequisite DAG.
  - **Conflict-safe undo/restore** records every AI change. It asks before overwriting edits you made afterwards, and reconciles synced Google Calendar events instead of orphaning them.
  - **Persistent Terra chat threads** stream over SSE, with clear states for refusals, timeouts and a missing API key.
- **🔒 Cross-User Security**: Strict IDOR protection, session isolation, user-scoped local storage, and CSRF token validation on all state-modifying endpoints.

---

## 🛠️ Tech Stack

- **Backend**: Python 3.12+, Flask, PostgreSQL via psycopg 3 + psycopg_pool (set `DATABASE_URL`), or SQLite as a zero-config fallback. Versioned SQL migrations live in `backend/migrations/`.
- **Frontend**: Vanilla JavaScript (ES6+), Modern CSS (`hub.css`), Jinja2 Templates, Lucide Icons
- **APIs & Integrations**: OpenAI API, Google Calendar API (OAuth 2.0)
- **Deployment & Hosting**: Render

---

## 📁 Repository Structure

```text
Smart-Planner_Main/
├── backend/
│   ├── ai.py               # Terra AI route handlers & prompt logic
│   ├── app.py              # Flask app factory & core blueprint registration
│   ├── auth.py             # User authentication & session management
│   ├── db.py               # Canonical database schema & connection helper
│   ├── focus.py            # Focus mode session management
│   ├── intelligence.py     # /api/intelligence: rebalance, ingest, revisions, metrics
│   ├── migrations/         # Versioned .sql migrations (postgres/ and sqlite/)
│   ├── services/           # MCTS scheduler, OpenAI client, ingest, revisions, DAG, dates
│   ├── planner.py          # Task CRUD & subtask recursive logic
│   └── validator.py        # Schedule payload validation
├── static/
│   ├── ai.js               # Terra AI frontend chat controller
│   ├── intelligence.js     # Rebalance / syllabus / history panels
│   ├── focus.js            # Focus session timer & audio controls
│   ├── hub.css             # Main stylesheet & theme definitions
│   └── planner.js          # Task manager frontend controller
├── templates/              # Jinja2 HTML layout templates
├── tests/                  # pytest suite (SQLite by default, Postgres via TEST_DATABASE_URL)
├── .env.example            # Environment setup template
├── .gitignore              # Repository exclusions
├── build.sh                # Production build pipeline
├── LICENSE                 # GNU AGPLv3 License
├── README.md               # Repository documentation
└── requirements.txt        # Python package dependencies
```

---

## 🚀 Quickstart Guide

### Prerequisites
- **Python**: `3.12` or higher installed
- **Git**: Installed on your system

### Local Installation

1. **Clone the repository:**
   ```bash
   git clone https://github.com/CoolCoderAran/Smart-Planner_Main.git
   cd Smart-Planner_Main
   ```

2. **Set up a virtual environment:**
   ```bash
   python -m venv venv
   source venv/bin/activate  # On Windows: venv\Scripts\activate
   ```

3. **Install dependencies:**
   ```bash
   pip install -r requirements.txt
   ```

4. **Configure environment variables:**
   ```bash
   cp .env.example .env
   ```
   Edit `.env` to include your Flask `SECRET_KEY`, `OPENAI_API_KEY`, and Google OAuth credentials.

5. **Initialize the database (applies all pending migrations; safe to re-run on existing data):**
   ```bash
   flask init-db
   ```
   To use PostgreSQL, set `DATABASE_URL=postgresql://...` first. `flask db-migrate` applies only new migrations.

6. **Run the development server:**
   ```bash
   python app.py
   ```
   Navigate to `http://127.0.0.1:5000` in your web browser.

7. **Run the tests:**
   ```bash
   pytest
   # against a disposable PostgreSQL database (migrations are applied; test users are added):
   TEST_DATABASE_URL=postgresql://user@localhost:5432/syllabix_test pytest
   ```

---

## 🛡️ Security Features

- **CSRF Protection**: All state-changing requests (`POST`, `PUT`, `DELETE`) require valid CSRF headers.
- **Data Isolation**: Database operations enforce ownership checks on `user_id` to prevent horizontal privilege escalation (IDOR).
- **Frontend History Scoping**: `localStorage` keys are explicitly scoped per username (`terra_chat_history_<username>`) to avoid cross-user chat leaks on shared devices.

---

## 📜 License

Distributed under the **GNU AGPLv3 License**. See `LICENSE` for more information.

## 🔐 Demo / Guest Credentials

To explore the application without creating a new account, you can log in using the following test credentials:

| Parameter | Credential |
| :--- | :--- |
| **Username** | `guest_student` |
| **Password** | `SmartPlanner2026!` |

> **Note:** The guest account includes pre-populated sample tasks, focus sessions, and achievements to give judges, testers, and auditors an instant view of the application's full feature set.
