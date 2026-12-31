"""The hand-over point: the person checks the application and submits it themselves."""

from rich.console import Console
from rich.markup import escape
from rich.panel import Panel

from applypilot.apply.bridge import Bridge
from applypilot.apply.documents import ApplicationDocuments

SUBMITTED, REUPLOAD, CONTINUE, LATER, SKIP, QUIT = "submitted", "reupload", "continue", "later", "skip", "quit"

_KEYS = {"s": SUBMITTED, "u": REUPLOAD, "c": CONTINUE, "l": LATER, "k": SKIP, "q": QUIT}

_MENU = """
  [bold]o[/bold]  open the resume and cover letter to edit them
  [bold]u[/bold]  upload my saved changes to the application
  [bold]c[/bold]  let ApplyPilot carry on (after a CAPTCHA, sign-in or fix)
  [bold]s[/bold]  I submitted it: record it as applied
  [bold]l[/bold]  do this one later
  [bold]k[/bold]  skip this job for good
  [bold]q[/bold]  quit"""


def _confirm(console: Console, question: str) -> bool:
    return console.input(f"{question} (y/n) ").strip().lower() in ("y", "yes")


def _reupload_question(changed: list[str]) -> str | None:
    return None if changed else "No saved changes found. Did you save in Word? Upload the files again anyway?"


def _submitted_question(changed: list[str]) -> str | None:
    return f"Your latest {' and '.join(changed)} wasn't uploaded. Did you submit it anyway?" if changed else None


_QUESTIONS = {REUPLOAD: _reupload_question, SUBMITTED: _submitted_question}


def ask_in_window(bridge: Bridge, job: dict, headline: str, checks: list[str],
                  docs: ApplicationDocuments, guard_off: bool = True) -> str:
    """Same as ask(), for a person who uses the ApplyPilot window."""
    bridge.send(
        "review", headline=headline, title=job["title"], site=job.get("site") or "", url=job["url"],
        checks=checks, folder=str(docs.folder), documents=[p.name for p in docs.files.values()], guard_off=guard_off,
    )
    while True:
        answer = bridge.answer()
        key = answer.get("choice")
        if key == "o":
            try:
                docs.open()
            except OSError:
                bridge.send("notice", text=f"Couldn't open the documents. They are in {docs.folder}")
            continue
        choice = _KEYS.get(key)
        if choice is None:
            continue
        question = _QUESTIONS.get(choice, lambda _: None)(docs.changed())
        if question and not answer.get("confirmed"):
            bridge.send("confirm", choice=key, question=question)
            continue
        bridge.send("review_done")
        return choice


def ask(console: Console, job: dict, headline: str, checks: list[str],
        docs: ApplicationDocuments, guard_off: bool = True) -> str:
    """Show what needs attention and return the person's choice.

    Text from the agent or the job site is escaped, because it isn't trusted.
    """
    lines = [f"[bold]{escape(headline)}[/bold]", escape(f"{job['title']} ({job.get('site') or 'unknown site'})")]
    if checks:
        lines += ["", "Check these answers:", *(f"  - {escape(c)}" for c in checks)]
    lines += ["", f"Documents: {escape(str(docs.folder))}", "The application is open in Chrome. Only you can submit it."]
    if not guard_off:
        lines.append("[yellow]If Chrome ignores your click on Submit, press l and run this job again.[/yellow]")
    console.print(Panel("\n".join(lines), title="ApplyPilot needs you", border_style="magenta"))

    while True:
        console.print(_MENU)
        try:
            key = console.input("\nYour choice: ").strip().lower()
        except EOFError:
            return QUIT
        if key == "o":
            try:
                docs.open()
                console.print("Edit, save, then press [bold]u[/bold] to upload your changes.")
            except OSError as e:
                console.print(f"Couldn't open them ({escape(str(e))}). They are in {escape(str(docs.folder))}")
            continue
        choice = _KEYS.get(key)
        if choice is None:
            continue
        question = _QUESTIONS.get(choice, lambda _: None)(docs.changed())
        if question and not _confirm(console, question):
            continue
        return choice
