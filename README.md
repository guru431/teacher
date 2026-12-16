<p align="center">
  <img src="app/web/static/icon.svg" alt="Teacher" width="88" height="88">
</p>

<h1 align="center">Teacher</h1>

<p align="center">
  <strong>A self-hosted AI homework tutor for families.</strong><br>
  Children get step-by-step hints based on their own textbooks. Parents can join the conversation.
</p>

<p align="center">
  <a href="README.md"><strong>English</strong></a> · <a href="README.ru.md">Русский</a><br>
  <a href="#features">Features</a> · <a href="#screenshots">Screenshots</a> ·
  <a href="#getting-started">Getting started</a> · <a href="#documentation">Documentation</a>
</p>

<p align="center">
  <img src="docs/stack.svg" alt="Self-hosted · Python 3.13+ · FastAPI · SQLite FTS5">
</p>

[![Family dashboard with a request for help and two student profiles](docs/screenshots/family.png)](docs/screenshots/family.png)

*Three eighths of the 24 pencils in a box are blue. How many blue pencils are there?* A child knows what to find but can't remember which number to divide by. The tutor explains what the denominator means, then asks the child to write the first step. [See the conversation](docs/screenshots/tutor.png).

Teacher connects that conversation to the child's homework, class schedule and books. A parent can read the steps so far and reply in the same thread. The child can come back later for a similar exercise or a quiz on the chapter.

> The app is called **Умники** in the Russian-language interface. All screenshots use fictional family profiles, schoolwork and conversations.

## Features

### Guided homework

- Type a problem, take a photo, record a question or attach several files. Review and correct the recognized text before starting.
- Work through **five stages** at the child's pace. Restate the problem, recall the rule, study a worked example with different numbers, choose a first step and check the result.
- Ask for a different explanation, move to the next hint or call a parent. Study mode keeps the latest hint and reply box in view.
- Explain a thought or submit a final answer from the same field. Teacher checks supported answers locally and recognizes equivalent forms such as `1.5`, `1,5` and `3/2`.

A separate solver supplies a reference answer when available. Teacher keeps it out of the hint prompt and checks generated hints for matching words and numbers. This reduces the risk of giving the answer away, but a model can still work it out. Quizzes deliberately show the correct answer after a mistake.

### Books and practice

- Keep textbooks, workbooks and test collections together by subject and school year. Add a table of contents by hand or import a PDF.
- Search chapter text, resume reading and ask a question from an open chapter. The tutor can use relevant passages even when the class has moved on.
- Try up to three related problems, take a quiz based on one chapter or revisit a missed question with the tutor. Spaced review brings topics back to the daily plan.

### The school week

- **Today** combines assignments due by the next school day, a topic to review and things to pack. Open an assignment directly in the tutor.
- Plan alternating weeks, holidays, cancellations and rescheduled lessons. A reminder to bring supplies follows the lesson when it moves.
- Mark a test on the calendar and pick chapters to study. The family shares a weekly goal, and each child has an individual activity streak.

### Parents and privacy

- Create a separate login for each child. Children see only their own work. A parent's reply is labelled **Adult** in the conversation. The progress report distinguishes checked answers from problems the child marked as solved.
- Review topics that need attention, blocked hints and estimated model costs across the family. Export a child's text records as JSON, remove a conversation with its attachments or set how long to keep original photos.
- Set text size, contrast, motion, theme and layout density per child. Add the app to a phone or tablet home screen.

In the documented deployment, **homework photos and voice recordings** are processed on the home network. The resulting text can enter a cloud-hosted conversation. Scans of published textbooks use a separate vision service that can also run in the cloud. See [data handling](docs/data-lifecycle.md).

## Screenshots

Open an image at full size or follow the [illustrated walkthrough](docs/screenshots/README.md). Desktop views use the light theme. Phone views show the dark theme.

| Today's plan | Homework and the weekly goal |
| --- | --- |
| [![Assignments, review topic and supplies to pack](docs/screenshots/today.png)](docs/screenshots/today.png) | [![A completed biology assignment and an open math problem](docs/screenshots/homework.png)](docs/screenshots/homework.png) |
| Textbook chapter | Chapter quiz |
| [![Finding a fraction of a number with a worked example](docs/screenshots/chapter.png)](docs/screenshots/chapter.png) | [![Two checked answers and two questions left](docs/screenshots/quiz.png)](docs/screenshots/quiz.png) |
| Ask from the textbook | Work through the problem |
| [![Question with the book, chapter and page selected](docs/screenshots/ask.png)](docs/screenshots/ask.png) | [![Second hint and a draft of the child's first step](docs/screenshots/tutor.png)](docs/screenshots/tutor.png) |
| Weekly schedule | Parent progress report |
| [![Lesson times, rooms and a reminder for art class](docs/screenshots/schedule.png)](docs/screenshots/schedule.png) | [![Checked and self-reported results, hint checks and topics to revisit](docs/screenshots/progress.png)](docs/screenshots/progress.png) |

<p align="center">
  <a href="docs/screenshots/tutor-mobile.png"><img src="docs/screenshots/tutor-mobile.png" alt="Guided problem solving on a phone" width="260"></a>
  &nbsp;
  <a href="docs/screenshots/quiz-mobile.png"><img src="docs/screenshots/quiz-mobile.png" alt="Chapter quiz on a phone" width="260"></a>
</p>

## Getting started

Already have a family account? [Sign in to the existing installation](https://teacher.example.com/login).

For a local installation, use **Python 3.13+** with SQLite FTS5. Accounts, schedules, homework lists and textbook search work without a model gateway. Start in the repository root and choose one shell.

### Windows PowerShell

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
$env:TEACHER_DB_PATH = "$PWD\data\local\teacher.db"
$env:TEACHER_FILES_ROOT = "$PWD\data\local\files"
$env:TEACHER_SESSION_SECRET = python -c "import secrets; print(secrets.token_urlsafe(32))"
$env:TEACHER_BASE_PATH = ""
$env:TEACHER_SECURE_COOKIES = "0"
New-Item -ItemType Directory -Force -Path $env:TEACHER_FILES_ROOT | Out-Null
```

### Bash on Linux or macOS

```bash
python3 -m venv .venv
source .venv/bin/activate
export TEACHER_DB_PATH="$PWD/data/local/teacher.db"
export TEACHER_FILES_ROOT="$PWD/data/local/files"
export TEACHER_SESSION_SECRET="$(python -c 'import secrets; print(secrets.token_urlsafe(32))')"
export TEACHER_BASE_PATH=""
export TEACHER_SECURE_COOKIES=0
mkdir -p "$TEACHER_FILES_ROOT"
```

### First run

Continue in the same shell. Importing `app.main` applies the database migrations before the account command runs. Choose a password of at least eight characters when prompted.

```sh
python -m pip install -e ".[dev]"
python -c "import app.main"
python -m app.accounts --add-parent parent
python -m app.backup
python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

Open [the local sign-in page](http://127.0.0.1:8000/login) as `parent`. Go to **Settings (Настройки) → New student or adult (Новый ученик или взрослый)**. Create a student login, add a subject and open the app as that student.

On subsequent runs, restore the environment and start Uvicorn. The commands above generate a temporary signing key, so a new key signs everyone out. Keep `TEACHER_SECURE_COOKIES=0` for local HTTP only. Use HTTPS, secure cookies and a persistent secret for deployment.

### Models and tests

- For hints, quizzes and recognition, set `LLM_GATEWAY_URL` (ending in `/v1`) and `GATEWAY_KEY_TEACHER` before starting the server. The gateway provides `chat`, `local-vision` for homework photos, `vision` for textbook scans and `/speech/lite/transcriptions` for dictation.
- The [configuration example](.env.example) shows the server settings. The CLI reads environment variables. To load a configured `.env` in Bash, run `set -a && . ./.env && set +a`.
- Run `python -m pytest` in the project virtual environment for the fast suite. Network tests run separately with `python -m pytest -m integration` and require configured services and credentials.

## Architecture

```mermaid
flowchart LR
    Browser["Browser or home screen app"] -->|HTTPS| Proxy["Apache"]
    Proxy -->|Unix socket| App["FastAPI and Jinja2"]
    App --> DB[("Local SQLite and FTS5")]
    App --> Files["Books and attachments"]
    App --> Gateway["Model gateway"]
    Gateway --> Local["Local photo recognition and dictation"]
    Gateway --> Text["Text tutoring and textbook OCR"]
```

FastAPI renders the pages with Jinja2. The frontend uses plain JavaScript and needs no build step. Keep SQLite on a local disk. The supplied systemd timer backs up the database daily. Back up uploaded files separately. The `/ready` endpoint checks the database, migrations and file storage, and requires a database backup from the last 48 hours.

## Documentation

The technical guides are in Russian.

| Guide | Contents |
| --- | --- |
| [Русское описание](README.ru.md) | Full project overview in Russian |
| [Screenshot walkthrough](docs/screenshots/README.md) | The student and parent workflows in both languages |
| [Feature status](TZ.md) | Implemented features, limitations and planned work |
| [Architecture](docs/architecture.md) | Design decisions and trade-offs |
| [Data lifecycle](docs/data-lifecycle.md) | Photo, audio and text processing, retention and deletion |
| [Server installation](deploy/install.md) | Debian, Apache, systemd, secrets and backups |
| [Development notes](CLAUDE.md) | Repository layout, conventions and test commands |
