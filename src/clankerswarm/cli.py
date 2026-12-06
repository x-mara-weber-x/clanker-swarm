"""The `clankerswarm` command."""

from __future__ import annotations

import argparse
import functools
import json
import os
import signal
import sys
import time
from dataclasses import asdict
from pathlib import Path

from clankerswarm import (
    callhooks,
    calls,
    config,
    db,
    design,
    engine,
    gitops,
    hooks,
    hosts,
    identity,
    liveness,
    messaging,
    paths,
    render,
    runner,
    skills,
    stats,
    titles,
    work,
)
from clankerswarm.bench import BenchError
from clankerswarm.bench import cli as bench_cli
from clankerswarm.providers import ProviderError, get_provider

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_USAGE = 2
EXIT_SHUT_DOWN = 3
EXIT_REFUSED = 4

SHUT_DOWN_TEXT = "The swarm is shut down. End your turn."
END_TURN_TEXT = "End your turn now: what you await comes back as your next input."
# How often the lead's `await` reads the store.
AWAIT_POLL_SECONDS = 1.0
# Commands that change shared state: refused for an agent while the swarm is shut down.
STATE_CHANGING = {
    "send",
    "topic create",
    "subscribe",
    "unsubscribe",
    "task add",
    "task remove",
    "task done",
    "item add",
    "item done",
    "item release",
}


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="clankerswarm")
    sub = parser.add_subparsers(dest="command", required=True)
    whoami = sub.add_parser("whoami", help="the resolved member and source metadata")
    whoami.add_argument("--json", action="store_true", help="print a JSON object")

    send = sub.add_parser("send", help="post a message, then receive everything unseen")
    target = send.add_mutually_exclusive_group()
    target.add_argument("--topic", help="the topic (default: this worktree's topic)")
    target.add_argument("--global", dest="global_", action="store_true", help="to #global")
    target.add_argument("--to", help="a direct message to one member")
    send.add_argument("--reply-to", type=int, help="the message id this answers")
    send.add_argument("text")
    send.add_argument("--json", action="store_true", help="print a JSON object")

    receive = sub.add_parser("receive", help="block until something unseen arrives")
    receive.add_argument("--timeout", type=float, help="seconds to wait (default: forever)")
    receive.add_argument("--json", action="store_true", help="print a JSON object")

    topic = sub.add_parser("topic", help="create or list topics")
    topic_sub = topic.add_subparsers(dest="topic_command", required=True)
    create = topic_sub.add_parser("create", help="create a topic, announced in #topics")
    create.add_argument("name")
    create.add_argument("--summary", required=True)
    create.add_argument("--json", action="store_true", help="print a JSON object")
    listing = topic_sub.add_parser("list", help="every topic")
    listing.add_argument("--json", action="store_true", help="print a JSON object")

    for name, help_text in (
        ("subscribe", "receive a topic's messages"),
        ("unsubscribe", "stop receiving a topic's messages"),
    ):
        cmd = sub.add_parser(name, help=help_text)
        cmd.add_argument("topic")
        if name == "subscribe":
            cmd.add_argument(
                "--from-start", action="store_true", help="from the topic's first message"
            )
        cmd.add_argument("--json", action="store_true", help="print a JSON object")

    task = sub.add_parser("task", help="add, list or remove tasks")
    task_sub = task.add_subparsers(dest="task_command", required=True)
    task_add = task_sub.add_parser("add", help="a task with its own worktree, branch and topic")
    task_add.add_argument("description")
    task_add.add_argument("--slug", help="the slug (default: from the five-word title)")
    task_list = task_sub.add_parser("list", help="every task")
    task_remove = task_sub.add_parser("remove", help="remove a task's worktree and branch")
    task_remove.add_argument("id", type=int)
    task_done = task_sub.add_parser("done", help="mark a task done once no item is open")
    task_done.add_argument("id", type=int)

    item = sub.add_parser("item", help="add, finish, release or list work items")
    item_sub = item.add_subparsers(dest="item_command", required=True)
    item_add = item_sub.add_parser("add", help="queue a work item for a role")
    item_add.add_argument("--task", type=int, required=True)
    item_add.add_argument("--role", required=True)
    item_add.add_argument("text")
    item_done = item_sub.add_parser("done", help="fast-forward the task branch to your item")
    item_done.add_argument("id", type=int)
    item_done.add_argument("summary")
    item_release = item_sub.add_parser("release", help="give the item back to the queue")
    item_release.add_argument("id", type=int)
    item_release.add_argument("why")
    item_list = item_sub.add_parser("list", help="every work item")
    item_list.add_argument("--task", type=int)
    run_cmd = sub.add_parser(
        "run", help="the swarm's lifetime: reconcile the host, then run the orchestrator"
    )
    run_cmd.add_argument(
        "--host",
        choices=hosts.HOST_CHOICES,
        help="where the agents run (default: herdr inside a herdr pane, else process)",
    )
    add_agent = sub.add_parser("add-agent", help="raise a role's count in clankerswarm.yaml")
    add_agent.add_argument("--role", required=True)
    add_agent.add_argument("--json", action="store_true", help="print a JSON object")
    stats_cmd = sub.add_parser(
        "stats", help="tokens, cost and time by task, item, role, member, call and call tree"
    )
    stats_cmd.add_argument("--task", type=int, help="only this task")
    stats_cmd.add_argument("--json", action="store_true", help="print a JSON object")

    bench_cli.add_parser(sub)
    _call_parsers(sub)

    hook = sub.add_parser("hook", help="the provider hooks (run by the agent CLI, not by hand)")
    hook_sub = hook.add_subparsers(dest="hook_command", required=True)
    hook_sub.add_parser("stop", help="the Stop hook: the checkpoint between turns")
    hook_sub.add_parser("ask", help="deny AskUserQuestion: there is no user")
    hook_sub.add_parser("call-stop", help="a call worker's Stop hook: hold its wait")
    hook_sub.add_parser("call-start", help="a call worker's SessionStart hook: where it stands")
    hook_sub.add_parser("call-compact", help="a call worker's PreCompact hook: its hand-off note")

    design_cmd = sub.add_parser(
        "design", help="cut the branch and worktree of a brief, then start the lead's brainstorm"
    )
    design_cmd.add_argument("brief", nargs="+", help="a brief (<name>.md) or a sentence")

    engine_cmd = sub.add_parser("engine", help="the project's engine: launches and resumes workers")
    engine_sub = engine_cmd.add_subparsers(dest="engine_command", required=True)
    engine_run = engine_sub.add_parser("run", help="run the engine here (`call` starts it)")
    engine_run.add_argument("--host", help="herdr or process (default: herdr inside herdr)")
    engine_sub.add_parser("status", help="whether the engine runs, and the open calls")
    engine_sub.add_parser("stop", help="stop the engine (SIGTERM)")
    for cmd in engine_sub.choices.values():
        cmd.add_argument("--json", action="store_true", help="print a JSON object")

    for cmd in (
        task_add, task_list, task_remove, task_done, item_add, item_done, item_release, item_list
    ):
        cmd.add_argument("--json", action="store_true", help="print a JSON object")
    return parser


def _call_parsers(sub) -> None:
    """The call verbs (record §6.2, §6.3): a worker is `CLANKERSWARM_CALL`, the lead its session."""
    call = sub.add_parser("call", help="call an agent by its skill; prints the call's id")
    call.add_argument("skill")
    call.add_argument("--input", action="append", default=[], metavar="K=V|K=@FILE",
                      help="a named input: literal text, or a file's text read now")
    call.add_argument("--context", action="append", default=[], metavar="REF",
                      help="a context reference (file:, outcome:, a log link)")
    call.add_argument("--tier", help="low, medium or max (default: agent.toml)")
    call.add_argument("--budget", type=float, help="the tree's budget in USD (a root call only)")
    call.add_argument("--lead", help="the lead's session id (default: CLAUDE_CODE_SESSION_ID)")
    call.add_argument("--json", action="store_true", help="print a JSON object")

    wait = sub.add_parser("await", help="await calls: a worker ends its turn, the lead blocks")
    wait.add_argument("calls", type=int, nargs="+")
    wait.add_argument("--any", action="store_true", help="wake on the first call that closes")
    wait.add_argument("--timeout", type=float, help="the lead's seconds to wait (default: forever)")
    wait.add_argument("--lead", help="the lead's session id (default: CLAUDE_CODE_SESSION_ID)")
    wait.add_argument("--json", action="store_true", help="print a JSON object")

    ret = sub.add_parser("return", help="a worker returns its outcome, once; the call closes")
    ret.add_argument("outcome", help="a JSON object")
    ret.add_argument("--json", action="store_true", help="print a JSON object")

    ask = sub.add_parser("ask", help="a worker asks its tree's lead, then waits for the answer")
    ask.add_argument("question")
    ask.add_argument("--option", action="append", default=[], help="an option and what it produces")
    ask.add_argument("--recommended", type=int, help="the recommended option, from 1")
    ask.add_argument("--json", action="store_true", help="print a JSON object")

    answer = sub.add_parser("answer", help="the lead answers a question; the asker wakes")
    answer.add_argument("question", type=int)
    answer.add_argument("text")
    answer.add_argument("--lead", help="the lead's session id (default: CLAUDE_CODE_SESSION_ID)")
    answer.add_argument("--json", action="store_true", help="print a JSON object")

    effect = sub.add_parser("effect", help="mark a side effect before (start) and after (done)")
    effect.add_argument("state", choices=("start", "done"))
    effect.add_argument("what")
    effect.add_argument("--json", action="store_true", help="print a JSON object")


class _Usage(Exception):
    """A call verb's argument is malformed (exit 2)."""


def _worker_call(env: dict[str, str]) -> int | None:
    value = env.get("CLANKERSWARM_CALL")
    if not value:
        return None
    try:
        return int(value)
    except ValueError as exc:
        raise calls.CallError(f"CLANKERSWARM_CALL={value!r} is not a call id") from exc


def _lead(args: argparse.Namespace, env: dict[str, str]) -> str:
    lead = getattr(args, "lead", None) or env.get("CLAUDE_CODE_SESSION_ID")
    if not lead:
        raise calls.CallError("no caller: run inside a Claude session or pass --lead <session>")
    return lead


def _need_worker(env: dict[str, str], verb: str) -> int:
    call_id = _worker_call(env)
    if call_id is None:
        raise calls.CallError(f"{verb} refused: only a worker (CLANKERSWARM_CALL) {verb}s")
    return call_id


def _ensure_engine(root: Path) -> None:
    """The engine started when none runs (record §6.6: the next command that finds it gone
    starts it again); a failure to start it is a warning, never the verb's failure."""
    try:
        engine.ensure_running(root)
    except OSError as exc:
        print(f"clankerswarm: the engine did not start: {exc}", file=sys.stderr)


def _call_verb(args: argparse.Namespace, conn, env: dict[str, str], cwd: Path, root: Path) -> int:
    parent = _worker_call(env)
    lead = "" if parent is not None else _lead(args, env)
    worktree = paths.checkout_root(cwd) or root
    skill_file = skills.resolve(worktree, args.skill)
    tier = args.tier or skills.tier_of(skill_file)
    effort = skills.effort_of(skill_file)
    config.model_for(root, tier)
    inputs = calls.parse_inputs(args.input, cwd=cwd)
    budget = args.budget
    if parent is None and budget is None:
        budget = config.load_config(root).budget_usd
    call, reattached = calls.open_call(
        conn, skill=args.skill, inputs=inputs, context=args.context, parent=parent, lead=lead,
        worktree=worktree, tier=tier, budget_usd=budget, effort=effort,
    )
    _ensure_engine(root)
    if args.json:
        print(json.dumps(
            {"call": call.id, "root": call.root, "depth": call.depth, "reattached": reattached}
        ))
    else:
        state = "re-attached" if reattached else "queued"
        print(f"Call {call.id} {state}: {call.skill} (root {call.root}, depth {call.depth}).")
    return EXIT_OK


def _await_verb(args: argparse.Namespace, conn, env: dict[str, str], cwd: Path, root: Path) -> int:
    mode = "any" if args.any else "all"
    waiter = _worker_call(env)
    if waiter is not None:
        wait = calls.register_wait(conn, waiter=waiter, lead=None, on=args.calls, mode=mode)
        _ensure_engine(root)  # the engine that resumes the worker once its wait has something
        if args.json:
            print(json.dumps({"wait": wait, "on": args.calls, "mode": mode, "next": END_TURN_TEXT}))
        else:
            print(END_TURN_TEXT)
        return EXIT_OK
    wait = calls.register_wait(conn, waiter=None, lead=_lead(args, env), on=args.calls, mode=mode)
    deadline = None if args.timeout is None else time.monotonic() + args.timeout
    while True:
        _ensure_engine(root)  # at entry and on each poll: an engine gone mid-wait starts again
        got = calls.ready(conn, wait)
        if got is not None:
            break
        if deadline is not None and time.monotonic() >= deadline:
            got = {"closed": [], "questions": [], "timeout": True}
            break
        time.sleep(AWAIT_POLL_SECONDS)
    if args.json:
        print(json.dumps(got))
    else:
        for closed in got["closed"]:
            print(f"Call {closed['call']} closed: {json.dumps(closed['outcome'])}")
        for question in got["questions"]:
            print(f"Question {question['id']} from call {question['call']}: {question['text']}")
            for n, option in enumerate(question["options"], 1):
                mark = " (recommended)" if question["recommended"] == n else ""
                print(f"  {n}. {option}{mark}")
        if got.get("timeout"):
            print("Nothing yet: await again.")
    return EXIT_OK


def _return_verb(args: argparse.Namespace, conn, env: dict[str, str], cwd: Path, root: Path) -> int:
    call_id = _need_worker(env, "return")
    try:
        outcome = json.loads(args.outcome)
    except ValueError as exc:
        raise _Usage(f"return: the outcome is not JSON: {exc}") from exc
    if not isinstance(outcome, dict):
        raise _Usage("return: the outcome must be a JSON object")
    calls.return_call(conn, call_id, outcome)
    if args.json:
        print(json.dumps({"call": call_id, "status": "closed"}))
    else:
        print(f"Call {call_id} returned. End your turn.")
    return EXIT_OK


def _ask_verb(args: argparse.Namespace, conn, env: dict[str, str], cwd: Path, root: Path) -> int:
    call_id = _need_worker(env, "ask")
    if args.recommended is not None and not 1 <= args.recommended <= len(args.option):
        raise _Usage(f"ask: --recommended {args.recommended} names no option")
    question = calls.ask(conn, call_id, args.question, args.option, args.recommended)
    if args.json:
        print(json.dumps({"question": question, "next": END_TURN_TEXT}))
    else:
        print(f"Question {question} asked. {END_TURN_TEXT}")
    return EXIT_OK


def _answer_verb(args: argparse.Namespace, conn, env: dict[str, str], cwd: Path, root: Path) -> int:
    lead = _lead(args, env)
    if calls.question_lead(conn, args.question) != lead:
        raise calls.CallError(f"question {args.question} is another lead's")
    calls.answer(conn, args.question, args.text)
    _ensure_engine(root)
    if args.json:
        print(json.dumps({"question": args.question, "answered": True}))
    else:
        print(f"Question {args.question} answered.")
    return EXIT_OK


def _effect_verb(args: argparse.Namespace, conn, env: dict[str, str], cwd: Path, root: Path) -> int:
    call_id = _need_worker(env, "effect")
    state = "started" if args.state == "start" else "done"
    calls.mark_effect(conn, call_id, args.what, state)
    if args.json:
        print(json.dumps({"call": call_id, "what": args.what, "state": state}))
    else:
        print(f"Effect {args.what} of call {call_id}: {state}.")
    return EXIT_OK


_CALL_VERBS = {
    "call": _call_verb,
    "await": _await_verb,
    "return": _return_verb,
    "ask": _ask_verb,
    "answer": _answer_verb,
    "effect": _effect_verb,
}


def _run_call_verb(args: argparse.Namespace) -> int:
    cwd = Path.cwd()
    env = dict(os.environ)
    root = paths.workspace_root(cwd)
    paths.ensure_checkout_cache(cwd)
    conn = db.connect(root)
    try:
        return _CALL_VERBS[args.command](args, conn, env, cwd, root)
    except calls.CallError as exc:
        print(f"clankerswarm: refused: {exc}", file=sys.stderr)
        return EXIT_REFUSED
    except config.ModelRefused as exc:
        print(f"clankerswarm: refused: {exc}", file=sys.stderr)
        return EXIT_REFUSED
    except _Usage as exc:
        print(f"clankerswarm: {exc}", file=sys.stderr)
        return EXIT_USAGE
    finally:
        conn.close()


def _is_agent(env: dict[str, str]) -> bool:
    return env.get("CLANKERSWARM_AGENT") == "1"


def _command_name(args: argparse.Namespace) -> str:
    if args.command == "topic":
        return f"topic {args.topic_command}"
    if args.command == "task":
        return f"task {args.task_command}"
    if args.command == "item":
        return f"item {args.item_command}"
    return args.command


def _print_deliveries(args: argparse.Namespace, deliveries, **extra) -> None:
    if args.json:
        print(render.json(deliveries, **extra))
    elif deliveries:
        print(render.text(deliveries))


def _titler(root: Path) -> work.Titler:
    """The five-word title call, reading `title_model` only when a title is made."""

    def make(text: str) -> str:
        try:
            model = config.load_config(root).title_model
        except config.ConfigError:
            model = config.Config().title_model
        return titles.make_title(text, model=model, one_shot=get_provider("claude").one_shot)

    return make


def _claim(root: Path) -> messaging.Claim:
    return functools.partial(work.claim_next, root=root, titler=_titler(root))


def _send(args, conn, env, cwd, root, member) -> int:
    worktree_topic = messaging.ensure_worktree_topic(conn, member, cwd, root)
    topic = args.topic
    if args.global_:
        topic = "global"
    if topic is None and args.to is None:
        if worktree_topic is None:
            raise messaging.Refused(
                "no worktree topic in the workspace root: name one with --topic, --global or --to"
            )
        topic = worktree_topic
    source = identity.source_for(env, cwd, member.id)
    message_id = messaging.post(
        conn, source, args.text, topic=topic, to=args.to, reply_to=args.reply_to
    )
    deliveries = messaging.checkpoint(conn, member, root, claim=_claim(root))
    if not args.json:
        where = f"#{messaging.topic_name(topic)}" if topic else args.to
        print(f"Sent #msg {message_id} to {where}.")
    _print_deliveries(args, deliveries, message_id=message_id)
    return EXIT_OK


def _receive(args, conn, env, cwd, root, member) -> int:
    messaging.ensure_worktree_topic(conn, member, cwd, root)
    # Only an agent waits out a shut-down swarm; guests and the orchestrator read at once.
    live = liveness.is_live if member.kind == "agent" else (lambda _root: True)
    deliveries = messaging.receive(
        conn, member, root, timeout=args.timeout, is_live=live, claim=_claim(root)
    )
    _print_deliveries(args, deliveries)
    return EXIT_OK


def _topic(args, conn, env, cwd, root, member) -> int:
    if args.topic_command == "create":
        name = messaging.topic_name(args.name)
        existed = conn.execute("SELECT 1 FROM topics WHERE name = ?", (name,)).fetchone()
        messaging.create_topic(conn, name, args.summary, "user", member.id)
        if args.json:
            print(json.dumps({"topic": name, "created": existed is None}))
        else:
            print(f"Topic #{name} {'exists' if existed else 'created'}.")
        return EXIT_OK
    rows = conn.execute("SELECT name, kind, summary FROM topics ORDER BY name").fetchall()
    if args.json:
        print(json.dumps({"topics": [dict(row) for row in rows]}))
    else:
        for row in rows:
            print(f"#{row['name']} ({row['kind']}): {row['summary'] or ''}")
    return EXIT_OK


def _subscription(args, conn, env, cwd, root, member) -> int:
    name = messaging.topic_name(args.topic)
    if args.command == "subscribe":
        messaging.subscribe(conn, member.id, name, from_start=args.from_start)
        verb = "Subscribed to"
    else:
        messaging.unsubscribe(conn, member.id, name)
        verb = "Unsubscribed from"
    if args.json:
        print(json.dumps({"topic": name, "subscribed": args.command == "subscribe"}))
    else:
        print(f"{verb} #{name}.")
    return EXIT_OK


def _task(args, conn, env, cwd, root, member) -> int:
    if args.task_command == "add":
        task = work.add_task(
            conn, root, args.description, slug=args.slug, creator=member.id, titler=_titler(root)
        )
        if args.json:
            print(json.dumps({"task": asdict(task)}))
        else:
            print(f"Task {task.id} added: {task.worktree} on {task.branch}, topic #{task.topic}.")
        return EXIT_OK
    if args.task_command == "remove":
        work.remove_task(conn, root, args.id)
        if args.json:
            print(json.dumps({"task": args.id, "removed": True}))
        else:
            print(f"Task {args.id} removed.")
        return EXIT_OK
    if args.task_command == "done":
        work.task_done(conn, root, member, args.id)
        if args.json:
            print(json.dumps({"task": args.id, "status": "done"}))
        else:
            print(f"Task {args.id} done.")
        return EXIT_OK
    tasks = work.list_tasks(conn)
    if args.json:
        print(json.dumps({"tasks": tasks}))
    else:
        for task in tasks:
            where = task["branch"] if task["worktree"] else "(removed)"
            print(f"{task['id']} #{task['topic']} {where}: {task['title'] or task['description']}")
    return EXIT_OK


def _item(args, conn, env, cwd, root, member) -> int:
    command = args.item_command
    if command == "add":
        item_id = work.add_item(conn, args.task, args.role, args.text, member.id)
        if args.json:
            print(json.dumps({"item": item_id, "task": args.task, "role": args.role}))
        else:
            print(f"Work item {item_id} queued for {args.role} in task {args.task}.")
        return EXIT_OK
    if command in ("done", "release"):
        if command == "done":
            work.item_done(conn, root, member, args.id, args.summary)
        else:
            work.item_release(conn, root, member, args.id, args.why)
        status = "done" if command == "done" else "queued"
        if args.json:
            print(json.dumps({"item": args.id, "status": status}))
        else:
            print(f"Work item {args.id} {'done' if command == 'done' else 'released'}.")
        return EXIT_OK
    items = work.list_items(conn, args.task)
    if args.json:
        print(json.dumps({"items": items}))
    else:
        for item in items:
            print(
                f"{item['id']} task {item['task']} {item['role']} {item['status']} "
                f"{item['claimed_by'] or '-'}: {item['title'] or item['text']}"
            )
    return EXIT_OK


_HANDLERS = {
    "send": _send,
    "receive": _receive,
    "topic": _topic,
    "subscribe": _subscription,
    "unsubscribe": _subscription,
    "task": _task,
    "item": _item,
}


def _run_member_command(args: argparse.Namespace) -> int:
    cwd = Path.cwd()
    env = dict(os.environ)
    root = paths.workspace_root(cwd)
    if (
        _command_name(args) in STATE_CHANGING
        and _is_agent(env)
        and not liveness.is_live(root)
    ):
        print(SHUT_DOWN_TEXT, file=sys.stderr)
        return EXIT_SHUT_DOWN
    paths.ensure_checkout_cache(cwd)
    conn = db.connect(root)
    try:
        member = identity.resolve_member(conn, env, cwd, root)
        return _HANDLERS[args.command](args, conn, env, cwd, root, member)
    finally:
        conn.close()


def _whoami(args: argparse.Namespace) -> int:
    cwd = Path.cwd()
    env = dict(os.environ)
    root = paths.workspace_root(cwd)
    paths.ensure_checkout_cache(cwd)
    conn = db.connect(root)
    try:
        member = identity.resolve_member(conn, env, cwd, root)
    finally:
        conn.close()
    source = identity.source_for(env, cwd, member.id)
    if args.json:
        print(json.dumps({"member": asdict(member), "source": asdict(source)}))
    else:
        role = f" ({member.role})" if member.role else ""
        print(f"{member.id}: {member.kind}{role}")
        for key, value in asdict(source).items():
            if key != "member":
                print(f"  {key}: {value if value is not None else '-'}")
    return EXIT_OK


def _add_agent(args: argparse.Namespace) -> int:
    """Raise the role's count by one; the live reconcile of `run` hires the agent."""
    if _is_agent(dict(os.environ)):
        print("clankerswarm: refused: agents never hire", file=sys.stderr)
        return EXIT_REFUSED
    paths.ensure_checkout_cache(Path.cwd())
    role = args.role
    if role in config.RESERVED_ROLES:
        raise config.ConfigError(f"role name {role!r} is reserved")
    root = paths.workspace_root(Path.cwd())
    if role not in config.load_config(root).roles:
        role_file = Path("clankerswarm") / "roles" / f"{role}.md"
        if not (root / role_file).is_file():
            raise config.ConfigError(f"role {role}: {role_file} is missing; write it first")
    count = config.bump_count(root, role)
    if args.json:
        print(json.dumps({"role": role, "count": count}))
    else:
        print(f"Role {role}: count {count}.")
    return EXIT_OK


def _run(args: argparse.Namespace) -> int:
    """`clankerswarm run`: returns when the orchestrator exits; the swarm is then shut down."""
    env = dict(os.environ)
    if _is_agent(env):
        print("clankerswarm: refused: an agent never runs the swarm", file=sys.stderr)
        return EXIT_REFUSED
    paths.ensure_checkout_cache(Path.cwd())
    root = paths.workspace_root(Path.cwd())
    host = hosts.choose_host(env, args.host, root=root)
    if isinstance(host, str):
        print(f"clankerswarm: refused: {host}", file=sys.stderr)
        return EXIT_REFUSED
    return runner.run(root, env, host=host)


def _stats(args: argparse.Namespace) -> int:
    """Read-only: the `usage` totals, as a table or (`--json`) the harness's input."""
    paths.ensure_checkout_cache(Path.cwd())
    root = paths.workspace_root(Path.cwd())
    conn = db.connect(root)
    try:
        data = stats.collect(conn, task=args.task)
    finally:
        conn.close()
    print(json.dumps(data) if args.json else stats.render(data))
    return EXIT_OK


_CALL_HOOKS = {
    "call-stop": callhooks.stop,
    "call-start": callhooks.session_start,
    "call-compact": callhooks.pre_compact,
}


def _hook(args: argparse.Namespace) -> int:
    """Read the hook JSON from stdin. A call worker (`CLANKERSWARM_CALL`) gets the call hooks
    and the ask denial; the roster's hooks print nothing without `CLANKERSWARM_AGENT=1`."""
    env = dict(os.environ)
    worker = bool(env.get("CLANKERSWARM_CALL"))
    if not worker and not _is_agent(env):
        return EXIT_OK
    if not worker and args.hook_command in _CALL_HOOKS:
        return EXIT_OK
    try:
        payload = json.load(sys.stdin)
    except ValueError:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    if worker and args.hook_command == "ask":
        print(callhooks.deny_ask(env))
        return EXIT_OK
    cwd = Path(payload.get("cwd") or Path.cwd())
    paths.ensure_checkout_cache(cwd)
    root = paths.workspace_root(cwd)
    if args.hook_command in _CALL_HOOKS:
        out = _CALL_HOOKS[args.hook_command](payload, env, root)
    elif not _is_agent(env):
        return EXIT_OK
    elif args.hook_command == "stop":
        out = hooks.stop_hook(payload, env, root, claim=_claim(root))
    else:
        out = hooks.ask_hook(payload, env, root=root)
    if out:
        print(out)
    return EXIT_OK


def _engine(args: argparse.Namespace) -> int:
    """`engine run` (holds the lock; exit 4 when another engine runs), `status`, `stop`."""
    env = dict(os.environ)
    root = paths.workspace_root(Path.cwd())
    paths.ensure_checkout_cache(Path.cwd())
    if args.engine_command == "status":
        state = engine.status(root)
        if args.json:
            print(json.dumps(state))
        elif state["running"]:
            print(f"Engine running (pid {state['pid']}): {state['open_calls']} open calls.")
        else:
            print(f"No engine running: {state['open_calls']} open calls.")
        return EXIT_OK
    if args.engine_command == "stop":
        pid = engine.running_pid(root)
        if pid is not None:
            try:
                os.kill(pid, signal.SIGTERM)
            except ProcessLookupError:
                pid = None
        if args.json:
            print(json.dumps({"stopped": pid}))
        else:
            print(f"Engine {pid} stopped." if pid else "No engine running.")
        return EXIT_OK
    if _worker_call(env) is not None:
        print("clankerswarm: refused: a call worker never runs the engine", file=sys.stderr)
        return EXIT_REFUSED
    if env.get("CLANKERSWARM_AGENT") == "1":
        print("clankerswarm: refused: an agent never runs the engine", file=sys.stderr)
        return EXIT_REFUSED
    host = hosts.choose_host(env, args.host, root=root)
    if isinstance(host, str):
        print(f"clankerswarm: refused: {host}", file=sys.stderr)
        return EXIT_REFUSED
    runner_engine = engine.Engine(root, host, get_provider("claude"))
    signal.signal(signal.SIGTERM, lambda signum, frame: runner_engine.stop())
    try:
        runner_engine.run()
    except engine.EngineLocked as exc:
        print(f"clankerswarm: refused: {exc}", file=sys.stderr)
        return EXIT_REFUSED
    finally:
        shutdown = getattr(host, "shutdown", None)
        if shutdown is not None:
            shutdown()  # the process host's workers end with it; the next engine resumes them
    if args.json:
        print(json.dumps({"stopped": os.getpid()}))
    return EXIT_OK


def _design(args: argparse.Namespace) -> int:
    """`design <brief>`: refused (exit 4) for a worker, and on every refusal of `design.start`."""
    env = dict(os.environ)
    if _worker_call(env) is not None:
        print("clankerswarm: refused: a call worker never starts a design", file=sys.stderr)
        return EXIT_REFUSED
    root = paths.workspace_root(Path.cwd())
    paths.ensure_checkout_cache(Path.cwd())
    try:
        return design.start(root, " ".join(args.brief), env=env)
    except design.DesignError as exc:
        print(f"clankerswarm: refused: {exc}", file=sys.stderr)
        return EXIT_REFUSED


def _bench(args: argparse.Namespace) -> int:
    """`bench run` / `bench compare`; a refusal is one line, before any container."""
    try:
        if args.bench_command == "run":
            return bench_cli.run(args)
        return bench_cli.compare(args)
    except BenchError as exc:
        print(f"clankerswarm: refused: {exc}", file=sys.stderr)
        return EXIT_REFUSED


def main(argv: list[str] | None = None) -> int:
    try:
        args = _parser().parse_args(argv)
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else EXIT_USAGE
    try:
        if args.command == "whoami":
            return _whoami(args)
        if args.command == "hook":
            return _hook(args)
        if args.command == "add-agent":
            return _add_agent(args)
        if args.command == "run":
            return _run(args)
        if args.command == "stats":
            return _stats(args)
        if args.command == "bench":
            return _bench(args)
        if args.command == "engine":
            return _engine(args)
        if args.command == "design":
            return _design(args)
        if args.command in _HANDLERS:
            return _run_member_command(args)
        if args.command in _CALL_VERBS:
            return _run_call_verb(args)
    except messaging.Refused as exc:
        print(f"clankerswarm: {exc}", file=sys.stderr)
        return EXIT_REFUSED
    except (
        paths.WorkspaceError,
        identity.IdentityError,
        messaging.MessagingError,
        gitops.GitError,
        config.ConfigError,
        ProviderError,
    ) as exc:
        print(f"clankerswarm: {exc}", file=sys.stderr)
        return EXIT_ERROR
    except KeyboardInterrupt:
        return 130
    return EXIT_USAGE


if __name__ == "__main__":
    sys.exit(main())
