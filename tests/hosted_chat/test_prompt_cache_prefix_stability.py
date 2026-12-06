"""Regression test: provider message prefixes stay stable without progressive fading (#470)."""

from types import SimpleNamespace

from workgate_chat.hosted_chat.control_host.compaction import (
    ForegroundCompaction,
)


class _FakeCheckpoint:
    def __init__(self) -> None:
        self.lease = SimpleNamespace(
            owner="owner",
            detached_task_id=None,
            wakeup_task_id=None,
        )
        self.scope = "child-scope"


class _FakeNode:
    def __init__(self, messages: list[dict]) -> None:
        self.checkpoint = _FakeCheckpoint()
        self._messages = messages
        self.validated: list[list[dict]] = []

    def project_messages(
        self, _state: object, *, include_resources: bool = True
    ) -> list[dict]:
        del include_resources
        return list(self._messages)

    def validate_model_input(
        self, _state: object, messages: list[dict]
    ) -> None:
        self.validated.append(messages)

    def require_file_grant(self, _messages: list[dict]) -> None:
        return None

    def project_skill_messages(self, messages: list[dict]) -> list[dict]:
        return messages

    def project_resource_messages(
        self, _state: object, messages: list[dict]
    ) -> list[dict]:
        return messages

    def project_file_messages(self, messages: list[dict]) -> list[dict]:
        return messages


def test_project_for_provider_preserves_large_tool_prefix_verbatim() -> None:
    large_arg = "x" * 12_000
    large_output = "y" * 16_000
    messages = [
        {"role": "user", "content": "Inspect the build log"},
        {
            "role": "assistant",
            "tool_calls": [
                {
                    "id": "call_1",
                    "type": "function",
                    "function": {
                        "name": "bash",
                        "arguments": f'{{"command":"{large_arg}"}}',
                    },
                }
            ],
        },
        {"role": "tool", "tool_call_id": "call_1", "content": large_output},
    ]
    node = _FakeNode(messages)
    compaction = ForegroundCompaction(
        node,  # type: ignore[arg-type]
        lambda *_args, **_kwargs: None,
        preempt=lambda: False,
    )

    projected_first = compaction.project_for_provider(object())  # type: ignore[arg-type]
    projected_second = compaction.project_for_provider(object())  # type: ignore[arg-type]

    assert projected_first == messages
    assert projected_second == messages
    assert len(node.validated) == 2
