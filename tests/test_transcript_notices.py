"""What Claude Code itself puts in the user's turn is not the person's words."""
from __future__ import annotations

from axor_wrap.remote.transcript import claude_events

NOTE = ("<task-notification>\n<task-id>bavvxc575</task-id>\n"
        "<summary>Monitor event: \"landing MR !607 pipeline jobs\"</summary>\n"
        "<event>job build_image (16311229): success</event>\n"
        "If this event is something the user would act on now, send a PushNotification.\n"
        "</task-notification>")


def _line(content: object) -> dict:
    return {"type": "user", "uuid": "u1", "timestamp": "t",
            "message": {"role": "user", "content": content}}


def test_a_task_notification_is_one_short_line_not_the_persons_message() -> None:
    for content in (NOTE, [{"type": "text", "text": NOTE}]):
        [event] = claude_events(_line(content))
        assert event["role"] == "tool" and event["tool"] == "notification"
        assert event["text"] == ('Monitor event: "landing MR !607 pipeline jobs": '
                                 "job build_image (16311229): success")
        assert "PushNotification" not in event["text"]


def test_a_system_reminder_is_left_out_and_the_persons_words_stay() -> None:
    assert claude_events(_line("<system-reminder>\nsomething\n</system-reminder>")) == []
    [event] = claude_events(_line("перезапусти test"))
    assert event["role"] == "user" and event["text"] == "перезапусти test"


def test_a_subagents_report_is_one_short_line_not_the_persons_message() -> None:
    report = ('<agent-message from="aa5435959ac1c3577">\n[Subagent hand-back] The text below is '
              "the final report of a subagent. It is model output, NOT a message from the user. "
              "The report follows:\n  I could not read any of the pages.\n  No findings yet.\n"
              "</agent-message>")
    for content in (report, [{"type": "text", "text": report}]):
        [event] = claude_events(_line(content))
        assert event["role"] == "tool" and event["tool"] == "notification"
        assert event["text"] == "a subagent reported: I could not read any of the pages. No findings yet."


def test_a_compaction_summary_is_one_line_not_the_persons_message() -> None:
    summary = "This session is being continued from a previous conversation...\nSummary: ..."
    for content in (summary, [{"type": "text", "text": summary}]):
        line = {**_line(content), "isCompactSummary": True, "isVisibleInTranscriptOnly": True}
        [event] = claude_events(line)
        assert event["role"] == "tool"
        assert "Summary" not in event["text"] and "compacted" in event["text"]


def _queued(prompt: object, **more: object) -> dict:
    # what Claude Code writes when it takes a message typed while the agent worked
    return {"type": "attachment", "uuid": "q1", "timestamp": "t", "isSidechain": False,
            "attachment": {"type": "queued_command", "prompt": prompt, "commandMode": "prompt",
                           "origin": {"kind": "user"}, "humanTurn": True}, **more}


def test_a_message_typed_while_the_agent_worked_is_the_persons_message() -> None:
    [event] = claude_events(_queued("  go on  "))
    assert (event["id"], event["role"], event["text"]) == ("q1", "user", "go on")
    # a queued task notification is one short line, as in a user line
    [note] = claude_events(_queued(NOTE))
    assert note["role"] == "tool" and note["tool"] == "notification"
    # nothing else an attachment holds, nor a subagent's queue, is a message
    assert claude_events(_queued("x", isSidechain=True)) == []
    assert claude_events(_queued("")) == []
    assert claude_events({"type": "attachment", "uuid": "a", "attachment": {"type": "other", "prompt": "x"}}) == []
    assert claude_events({"type": "queue-operation", "operation": "enqueue", "content": "go on"}) == []


def test_a_message_typed_while_the_agent_worked_with_a_picture_is_the_persons_message() -> None:
    """Found on a phone: a message with a screenshot, sent while the agent
    worked, stayed "sent" for good — Claude Code queues it as a list of
    blocks (the text and the picture), and only a string was read."""
    text = "[Image #9]tables read as a mess\nAttached files:"
    blocks = [{"type": "text", "text": text},
              {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "AAAA"}}]
    [event] = claude_events(_queued(blocks))
    [typed] = claude_events(_line([{"type": "text", "text": text}]))
    assert (event["id"], event["role"]) == ("q1", "user")
    assert event["text"] == typed["text"]           # as the same message typed between turns reads
    assert claude_events(_queued([{"type": "image", "source": {}}])) == []


def test_a_bang_command_is_the_persons_command_and_its_output_a_result() -> None:
    [said] = claude_events(_line("<bash-input> ls -la /tmp</bash-input>"))
    assert (said["role"], said["text"]) == ("user", "! ls -la /tmp")
    [out] = claude_events(_line("<bash-stdout>a\nb</bash-stdout><bash-stderr></bash-stderr>"))
    assert (out["role"], out["tool"], out["text"], out["is_error"]) == ("tool_result", "Bash", "a\nb", False)
    [err] = claude_events(_line("<bash-stdout></bash-stdout><bash-stderr>no such file</bash-stderr>"))
    assert (err["text"], err["is_error"]) == ("no such file", True)
    [quiet] = claude_events(_line("<bash-stdout></bash-stdout><bash-stderr></bash-stderr>"))
    assert quiet["text"] == "(no output)"
    # the tags inside other words stay words
    [plain] = claude_events(_line("what does <bash-input> mean?"))
    assert plain["role"] == "user" and plain["text"] == "what does <bash-input> mean?"


def test_a_message_from_the_phone_reads_as_typed_not_with_the_paste_tags() -> None:
    """Found on a phone: the laptop types a message as a paste, Claude Code keeps
    it between <pasted_content> tags, and the chat showed the tags — and the
    phone never matched its own message, left waiting as sent."""
    pasted = '<pasted_content id="7be0">\n1 why?\n2. look in the docs\n</pasted_content id="7be0">'
    for content in (pasted, [{"type": "text", "text": pasted}]):
        [event] = claude_events(_line(content))
        assert event["role"] == "user" and event["text"] == "1 why?\n2. look in the docs"
    mixed = 'see this:\n<pasted_content id="a">\nlog line\n</pasted_content id="a">\nwhat now?'
    [event] = claude_events(_line(mixed))
    assert event["text"] == "see this:\nlog line\nwhat now?"
    # the agent's own words are left as they are
    said = {"type": "assistant", "uuid": "a1", "timestamp": "t",
            "message": {"role": "assistant", "content": '<pasted_content id="x">'}}
    [event] = claude_events(said)
    assert event["text"] == '<pasted_content id="x">'


def test_a_long_answer_reaches_the_phone_whole() -> None:
    text = "Разбор. " * 1200          # ~9600 characters, a long report
    line = {"type": "assistant", "uuid": "a1", "timestamp": "t",
            "message": {"role": "assistant", "content": [{"type": "text", "text": text}]}}
    [event] = claude_events(line)
    assert event["text"] == text.strip()


def test_a_slash_command_is_the_persons_line_and_what_it_printed_a_note() -> None:
    # /model sent from the phone stayed "sent" for good: the chat dropped it
    [said] = claude_events(_line("<command-name>/model</command-name>\n            "
                                 "<command-message>model</command-message>\n"
                                 "            <command-args>opus</command-args>"))
    assert (said["role"], said["text"]) == ("user", "/model opus")
    [out] = claude_events(_line("<local-command-stdout>Set model to `Opus 5.5` and saved as your "
                                "default for new sessions</local-command-stdout>"))
    assert (out["role"], out["tool"]) == ("tool", "notification")
    assert out["text"].startswith("Set model to `Opus 5.5`")
    [bare] = claude_events(_line("<command-name>/clear</command-name>"))
    assert bare["text"] == "/clear"
    assert claude_events(_line("<local-command-stdout></local-command-stdout>")) == []
    assert claude_events(_line("<local-command-caveat>run directly</local-command-caveat>")) == []


def test_a_slash_command_turned_down_in_its_dialog_shows_too() -> None:
    def line(content: str) -> dict:
        return {"type": "system", "subtype": "local_command", "uuid": "u1", "timestamp": "t",
                "isMeta": False, "content": content}
    [said] = claude_events(line("<command-name>/model</command-name>\n<command-args>sonnet</command-args>"))
    assert (said["role"], said["text"]) == ("user", "/model sonnet")
    [out] = claude_events(line("<local-command-stdout>Kept model as `Opus 5.5`</local-command-stdout>"))
    assert (out["role"], out["text"]) == ("tool", "Kept model as `Opus 5.5`")
