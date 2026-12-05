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


def test_a_compaction_summary_is_one_line_not_the_persons_message() -> None:
    summary = "This session is being continued from a previous conversation...\nSummary: ..."
    for content in (summary, [{"type": "text", "text": summary}]):
        line = {**_line(content), "isCompactSummary": True, "isVisibleInTranscriptOnly": True}
        [event] = claude_events(line)
        assert event["role"] == "tool"
        assert "Summary" not in event["text"] and "compacted" in event["text"]
