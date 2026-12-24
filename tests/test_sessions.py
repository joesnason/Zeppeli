"""Automated tests for core/sessions.py — no Ollama/network dependency.
Safe to run anytime and exits non-zero on failure, unlike test_tool_call.py.

Covers:
- short_id()/default_title()/session_file_path()
- create_session() shape (id length, provider, empty history/runs)
- append_history_from_messages() for all three roles, including a single
  AIMessage carrying multiple tool_calls (split into multiple entries) and
  the toolResult "ok" heuristic (Error:/CANCELLED strings -> ok=False)
- finish_run_from_messages() completed/failed classification and stats
- save_session()/_write_json_atomic(): directory auto-creation, valid
  JSON on disk, atomicity (no leftover temp files, no corruption on an
  injected write failure), and that save_session() swallows errors
- the background write queue: save_session() returns without blocking on a
  slow write, queued writes are processed in FIFO order (last call always
  wins), the writer thread survives an individual write failure and keeps
  processing later items, and flush_pending_writes() returns immediately
  on an empty queue
- StoredSession.to_dict()/from_dict() round-trip
- an integration test: ui.repl.main(prompt=...) with load_llm/run_turn
  monkeypatched (as test_permission_modes.py already does) plus
  core.sessions.SESSIONS_DIR redirected to a temp dir (via the shared
  tmp_zeppeli_dirs fixture, tests/conftest.py), asserting exactly one
  session-<8char>.json file is created
- resume: load_session()/find_latest_session()/messages_from_history(),
  cli.py's --resume, and ui.repl.main(resume_session=...)
"""

import json
import time
import uuid

import pytest
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage

import core.sessions as sessions
import cli
import ui.repl as repl
from core.sessions import (
    SessionLoadError,
    StoredSession,
    append_history_from_messages,
    create_session,
    default_title,
    find_latest_session,
    finish_run_from_messages,
    load_session,
    messages_from_history,
    save_session,
    session_file_path,
    short_id,
    start_run,
)


def test_short_id_truncates_to_8():
    full = str(uuid.uuid4())
    assert short_id(full) == full[:8]
    assert len(short_id(full)) == 8


def test_default_title_basename():
    assert default_title("/Users/x/workspace/ollama") == "ollama"


def test_default_title_root_fallback():
    assert default_title("/") == "/"


def test_session_file_path_shape(tmp_zeppeli_dirs):
    p = session_file_path("a1b2c3d4")
    assert p == sessions.SESSIONS_DIR / "session-a1b2c3d4.json"


def test_create_session_shape():
    s = create_session(str(uuid.uuid4()), "/Users/x/workspace/ollama", "gemma4:26b")
    assert len(s.id) == 8
    assert s.provider == "ollama"
    assert s.model == "gemma4:26b"
    assert s.title == "ollama"
    assert s.createdAt == s.updatedAt
    assert s.history == []
    assert s.runs == []
    assert s.ollamaUrl is None
    assert s.lmStudioUrl is None
    assert s.version == 1


def _fresh_session():
    return create_session(str(uuid.uuid4()), "/tmp/proj", "gemma4:26b")


def test_append_history_skips_system_message():
    s = _fresh_session()
    messages = [SystemMessage(content="sys"), HumanMessage(content="hi")]
    append_history_from_messages(s, messages, 0)
    assert len(s.history) == 1
    assert s.history[0].role == "user"


def test_append_history_human_message():
    s = _fresh_session()
    messages = [HumanMessage(content="hello there")]
    append_history_from_messages(s, messages, 0)
    assert s.history[0].role == "user"
    assert s.history[0].content == "hello there"
    assert s.history[0].toolCall is None
    assert s.history[0].toolResult is None


def test_append_history_ai_message_no_tool_calls():
    s = _fresh_session()
    messages = [AIMessage(content="final answer")]
    append_history_from_messages(s, messages, 0)
    assert len(s.history) == 1
    assert s.history[0].role == "assistant"
    assert s.history[0].content == "final answer"
    assert s.history[0].toolCall is None


def test_append_history_ai_message_single_tool_call():
    s = _fresh_session()
    ai = AIMessage(content="", tool_calls=[
        {"name": "list_files", "args": {"path": "."}, "id": "call_1"},
    ])
    append_history_from_messages(s, [ai], 0)
    assert len(s.history) == 1
    entry = s.history[0]
    assert entry.role == "assistant"
    assert entry.toolCall.tool == "list_files"
    assert entry.toolCall.args == {"path": "."}


def test_append_history_ai_message_multiple_tool_calls_splits_entries():
    s = _fresh_session()
    ai = AIMessage(content="thinking...", tool_calls=[
        {"name": "list_files", "args": {"path": "."}, "id": "call_1"},
        {"name": "read_file", "args": {"path": "a.txt"}, "id": "call_2"},
    ])
    append_history_from_messages(s, [ai], 0)
    assert len(s.history) == 2
    assert s.history[0].content == "thinking..."
    assert s.history[0].toolCall.tool == "list_files"
    assert s.history[1].content == ""  # text only attached to the first entry
    assert s.history[1].toolCall.tool == "read_file"


def test_append_history_tool_message_ok():
    s = _fresh_session()
    tm = ToolMessage(content="Wrote 12 bytes to a.txt", tool_call_id="call_1")
    append_history_from_messages(s, [tm], 0)
    assert s.history[0].role == "tool"
    assert s.history[0].toolResult.ok is True
    assert s.history[0].toolResult.output == "Wrote 12 bytes to a.txt"


def test_append_history_tool_message_error_is_not_ok():
    s = _fresh_session()
    tm = ToolMessage(content="Error: file not found: a.txt", tool_call_id="call_1")
    append_history_from_messages(s, [tm], 0)
    assert s.history[0].toolResult.ok is False


def test_append_history_tool_message_cancelled_is_not_ok():
    s = _fresh_session()
    tm = ToolMessage(
        content="[write_file] CANCELLED: the user denied permission.",
        tool_call_id="call_1",
    )
    append_history_from_messages(s, [tm], 0)
    assert s.history[0].toolResult.ok is False


def test_append_history_tool_message_prefers_full_output():
    s = _fresh_session()
    tm = ToolMessage(
        content="[truncated 20 lines]",
        tool_call_id="call_1",
        additional_kwargs={"full_output": "the full untruncated output"},
    )
    append_history_from_messages(s, [tm], 0)
    assert s.history[0].toolResult.output == "the full untruncated output"


def test_append_history_tool_message_falls_back_to_content_without_full_output():
    s = _fresh_session()
    tm = ToolMessage(content="ok", tool_call_id="call_1")
    append_history_from_messages(s, [tm], 0)
    assert s.history[0].toolResult.output == "ok"


def test_append_history_start_index_offset():
    s = _fresh_session()
    messages = [SystemMessage(content="sys"), HumanMessage(content="first"),
                HumanMessage(content="second")]
    append_history_from_messages(s, messages, 2)
    assert len(s.history) == 1
    assert s.history[0].content == "second"


def test_finish_run_completed():
    run = start_run()
    ai = AIMessage(content="done", usage_metadata={
        "input_tokens": 10, "output_tokens": 5, "total_tokens": 15,
    })
    finish_run_from_messages(run, [HumanMessage(content="hi"), ai], duration_ms=250)
    assert run.status == "completed"
    assert run.completedAt is not None
    assert run.stats.turns == 1
    assert run.stats.toolCalls == 0
    assert run.stats.durationMs == 250
    assert run.stats.inputTokens == 10
    assert run.stats.outputTokens == 5


def test_finish_run_completed_counts_tool_calls_across_hops():
    run = start_run()
    ai1 = AIMessage(content="", tool_calls=[
        {"name": "list_files", "args": {}, "id": "call_1"},
    ])
    tm = ToolMessage(content="ok", tool_call_id="call_1")
    ai2 = AIMessage(content="final")
    finish_run_from_messages(run, [HumanMessage(content="hi"), ai1, tm, ai2], duration_ms=1)
    assert run.status == "completed"
    assert run.stats.turns == 2  # ai1 + ai2
    assert run.stats.toolCalls == 1


def test_finish_run_failed_stream_returned_none_first_hop():
    run = start_run()
    # run_turn() appended the HumanMessage, then stream_response() returned
    # None -> run_turn() returned early, so the last appended message is
    # the HumanMessage itself.
    finish_run_from_messages(run, [HumanMessage(content="hi")], duration_ms=5)
    assert run.status == "failed"
    assert run.error is not None


def test_finish_run_failed_stream_returned_none_after_tool_hop():
    run = start_run()
    ai1 = AIMessage(content="", tool_calls=[
        {"name": "list_files", "args": {}, "id": "call_1"},
    ])
    tm = ToolMessage(content="ok", tool_call_id="call_1")
    finish_run_from_messages(run, [HumanMessage(content="hi"), ai1, tm], duration_ms=5)
    assert run.status == "failed"


def test_save_session_creates_directory_and_valid_json(tmp_zeppeli_dirs):
    s = _fresh_session()
    save_session(s)
    sessions.flush_pending_writes()
    path = session_file_path(s.id)
    assert path.is_file()
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    assert data["version"] == 1
    assert data["id"] == s.id
    assert data["provider"] == "ollama"


def test_save_session_writes_readable_utf8_not_escaped(tmp_zeppeli_dirs):
    s = _fresh_session()
    s.title = "8月17日"
    save_session(s)
    sessions.flush_pending_writes()
    raw = session_file_path(s.id).read_text(encoding="utf-8")
    assert "8月17日" in raw
    assert "\\u6708" not in raw


def test_save_session_no_leftover_temp_files(tmp_zeppeli_dirs):
    s = _fresh_session()
    save_session(s)
    sessions.flush_pending_writes()
    leftovers = list(sessions.SESSIONS_DIR.glob(".tmp-session-*"))
    assert leftovers == []


def test_save_session_swallows_write_failure(tmp_zeppeli_dirs, monkeypatch):
    monkeypatch.setattr(
        sessions, "_write_json_atomic",
        lambda path, data: (_ for _ in ()).throw(OSError("disk full")),
    )
    s = _fresh_session()
    save_session(s)  # must not raise
    sessions.flush_pending_writes()  # background thread must not raise either


def test_write_json_atomic_raises_and_cleans_up_temp_file(tmp_zeppeli_dirs, monkeypatch):
    monkeypatch.setattr(
        json, "dump", lambda *a, **k: (_ for _ in ()).throw(ValueError("boom")),
    )
    s = _fresh_session()
    try:
        sessions._write_json_atomic(session_file_path(s.id), s.to_dict())
        assert False, "expected an exception"
    except ValueError:
        pass
    assert not session_file_path(s.id).exists()
    leftovers = list(sessions.SESSIONS_DIR.glob(".tmp-session-*"))
    assert leftovers == []


def test_save_session_does_not_block_caller(tmp_zeppeli_dirs, monkeypatch):
    original = sessions._write_json_atomic

    def _slow_write(path, data):
        time.sleep(0.3)
        original(path, data)

    monkeypatch.setattr(sessions, "_write_json_atomic", _slow_write)
    s = _fresh_session()
    t0 = time.monotonic()
    save_session(s)
    elapsed = time.monotonic() - t0
    assert elapsed < 0.1, f"save_session() blocked for {elapsed}s — should return immediately"
    sessions.flush_pending_writes()
    assert session_file_path(s.id).is_file()


def test_save_session_processes_writes_in_order(tmp_zeppeli_dirs):
    s = _fresh_session()
    s.title = "first"
    save_session(s)
    s.title = "second"
    save_session(s)
    sessions.flush_pending_writes()
    with open(session_file_path(s.id), encoding="utf-8") as f:
        data = json.load(f)
    assert data["title"] == "second"


def test_writer_thread_survives_a_failed_write(tmp_zeppeli_dirs, monkeypatch):
    original = sessions._write_json_atomic
    calls = {"n": 0}

    def _fail_once_then_succeed(path, data):
        calls["n"] += 1
        if calls["n"] == 1:
            raise OSError("simulated failure on first write")
        original(path, data)

    monkeypatch.setattr(sessions, "_write_json_atomic", _fail_once_then_succeed)
    s1 = _fresh_session()
    s2 = _fresh_session()
    save_session(s1)  # this one fails inside the writer thread
    save_session(s2)  # the thread must still process this one
    sessions.flush_pending_writes()
    assert not session_file_path(s1.id).exists()
    assert session_file_path(s2.id).is_file()


def test_flush_pending_writes_on_empty_queue_returns_immediately(tmp_zeppeli_dirs):
    t0 = time.monotonic()
    sessions.flush_pending_writes()
    assert time.monotonic() - t0 < 0.1


def test_stored_session_round_trip():
    s = _fresh_session()
    ai = AIMessage(content="", tool_calls=[{"name": "list_files", "args": {}, "id": "c1"}])
    append_history_from_messages(s, [HumanMessage(content="hi"), ai], 0)
    run = start_run()
    finish_run_from_messages(run, [HumanMessage(content="hi"), AIMessage(content="ok")], 10)
    s.runs.append(run)

    restored = StoredSession.from_dict(s.to_dict())
    assert restored.id == s.id
    assert restored.provider == s.provider
    assert len(restored.history) == len(s.history)
    assert restored.history[0].role == s.history[0].role
    assert restored.runs[0].status == s.runs[0].status
    assert restored.runs[0].stats.turns == s.runs[0].stats.turns


def test_main_prompt_mode_writes_one_session_file(tmp_zeppeli_dirs, monkeypatch):
    monkeypatch.setattr(repl, "load_llm", lambda **k: object())
    monkeypatch.setattr(repl, "model_supports_reasoning", lambda *a, **k: False)  # no real Ollama call
    monkeypatch.setattr(repl, "get_context_window", lambda *a, **k: None)  # no real Ollama call

    async def _fake_run_turn(llm_with_tools, messages, user_input, console, live, initial_cwd,
                              mode, images=None, session_id=None, run_id=None, reasoning=False,
                              context_window=None):
        messages.append(HumanMessage(content=user_input))
        messages.append(AIMessage(content="hi back"))

    monkeypatch.setattr(repl, "run_turn", _fake_run_turn)

    repl.main(prompt="hi", mode="approval")
    files = list(sessions.SESSIONS_DIR.glob("session-*.json"))
    assert len(files) == 1
    with open(files[0], encoding="utf-8") as f:
        data = json.load(f)
    assert len(data["runs"]) == 1
    assert data["runs"][0]["status"] == "completed"
    assert len(data["history"]) == 2


# --- resume -------------------------------------------------------------------

def _stored(cwd="/x", text="hi", updated=None):
    s = create_session(str(uuid.uuid4()), cwd, "m")
    if text:
        append_history_from_messages(s, [HumanMessage(content=text), AIMessage(content="yo")], 0)
    if updated:
        s.updatedAt = updated
    sessions._write_json_atomic(session_file_path(s.id), s.to_dict())
    return s


def test_messages_from_history_round_trip():
    long_output = "\n".join(f"line {i}" for i in range(100))
    original = [
        HumanMessage(content="q"),
        AIMessage(content="looking", tool_calls=[
            {"name": "list_files", "args": {"path": "."}, "id": "a"},
            {"name": "read_file", "args": {"path": "f"}, "id": "b"},
        ]),
        ToolMessage(content="first", tool_call_id="a"),
        ToolMessage(content="cut", tool_call_id="b", additional_kwargs={"full_output": long_output}),
        AIMessage(content="", tool_calls=[{"name": "list_files", "args": {}, "id": "c"}]),
        ToolMessage(content="third", tool_call_id="c"),
        AIMessage(content="done"),
    ]
    s = _fresh_session()
    append_history_from_messages(s, original, 0)
    rebuilt = messages_from_history(s.history)

    assert [type(m) for m in rebuilt] == [type(m) for m in original]
    assert rebuilt[1].content == "looking"
    assert [(c["name"], c["args"]) for c in rebuilt[1].tool_calls] == [
        ("list_files", {"path": "."}), ("read_file", {"path": "f"})]
    ids = [c["id"] for m in rebuilt if isinstance(m, AIMessage) for c in m.tool_calls]
    assert len(set(ids)) == 3
    assert [m.tool_call_id for m in rebuilt if isinstance(m, ToolMessage)] == ids
    assert "[truncated" in rebuilt[3].content
    assert rebuilt[3].additional_kwargs["full_output"] == long_output

    again = _fresh_session()
    append_history_from_messages(again, rebuilt, 0)
    strip = [{k: v for k, v in m.to_dict().items() if k != "timestamp"} for m in s.history]
    assert strip == [{k: v for k, v in m.to_dict().items() if k != "timestamp"} for m in again.history]


def test_messages_from_history_repairs_unpaired_tool_entries():
    s = _fresh_session()
    append_history_from_messages(s, [
        ToolMessage(content="orphan", tool_call_id="z"),
        HumanMessage(content="q"),
        AIMessage(content="", tool_calls=[{"name": "list_files", "args": {}, "id": "a"}]),
        HumanMessage(content="next"),
    ], 0)
    rebuilt = messages_from_history(s.history)
    assert [type(m) for m in rebuilt] == [HumanMessage, AIMessage, ToolMessage, HumanMessage]
    assert rebuilt[2].tool_call_id == rebuilt[1].tool_calls[0]["id"]
    assert rebuilt[2].content.startswith("Error:")


def test_load_session_by_short_or_full_id(tmp_zeppeli_dirs):
    s = _stored()
    assert load_session(s.id).to_dict() == s.to_dict()
    assert load_session(s.id.upper() + str(uuid.uuid4())[8:]).id == s.id


@pytest.mark.parametrize("bad", ["../../etc", "abc", "zzzzzzzz", "deadbeef/../x", "deadbeef"])
def test_load_session_bad_or_missing_id(tmp_zeppeli_dirs, bad):
    with pytest.raises(SessionLoadError):
        load_session(bad)


@pytest.mark.parametrize("text", ["{not json", "[]", "{}"])
def test_load_session_corrupt_file(tmp_zeppeli_dirs, text):
    sessions.SESSIONS_DIR.mkdir(parents=True)
    session_file_path("deadbeef").write_text(text)
    with pytest.raises(SessionLoadError):
        load_session("deadbeef")
    assert find_latest_session("/x") is None


def test_find_latest_session_filters_by_cwd_and_history(tmp_zeppeli_dirs):
    assert find_latest_session("/x") is None  # directory doesn't exist yet
    _stored(updated="2026-01-01T00:00:00+00:00")
    newest = _stored(updated="2026-01-02T00:00:00+00:00")
    _stored(cwd="/other", updated="2026-01-03T00:00:00+00:00")
    _stored(text=None, updated="2026-01-04T00:00:00+00:00")
    assert find_latest_session("/x").id == newest.id


def test_cli_resume_flag(tmp_zeppeli_dirs, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert cli._resolve_resume(cli._parse_args([])) is None
    for argv in (["--resume"], ["--resume", "deadbeef"], ["--resume", "../x"]):
        with pytest.raises(SystemExit) as e:
            cli._resolve_resume(cli._parse_args(argv))
        assert e.value.code == 2
    s = _stored(cwd=str(tmp_path.cwd()))
    args = cli._parse_args(["--resume", "-p", "hello"])
    assert args.prompt == "hello"
    assert cli._resolve_resume(args).id == s.id
    assert cli._resolve_resume(cli._parse_args(["--resume", s.id])).id == s.id


def test_main_resume_continues_same_session_file(tmp_zeppeli_dirs, monkeypatch, capsys):
    monkeypatch.setattr(repl, "load_llm", lambda **k: object())
    monkeypatch.setattr(repl, "model_supports_reasoning", lambda *a, **k: False)
    monkeypatch.setattr(repl, "get_context_window", lambda *a, **k: None)
    seen = {}

    async def _fake_run_turn(llm, messages, user_input, *a, **k):
        seen["messages"] = list(messages)
        messages.append(HumanMessage(content=user_input))
        messages.append(AIMessage(content="ok"))

    monkeypatch.setattr(repl, "run_turn", _fake_run_turn)
    repl.main(prompt="first")
    full_id = repl._session_state["id"]
    capsys.readouterr()

    repl.main(prompt="second", model="other", resume_session=load_session(full_id))

    assert repl._session_state["id"] == full_id
    assert [type(m) for m in seen["messages"]] == [SystemMessage, HumanMessage, AIMessage]
    assert len(list(sessions.SESSIONS_DIR.glob("*.json"))) == 1
    stored = load_session(full_id)
    assert [m.content for m in stored.history] == ["first", "ok", "second", "ok"]
    assert len(stored.runs) == 2
    assert stored.model == "other"
    out = capsys.readouterr()
    assert "Resumed session" in out.err and "Resumed session" not in out.out
