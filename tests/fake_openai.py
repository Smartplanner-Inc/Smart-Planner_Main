"""Minimal stand-ins for the OpenAI SDK objects our code touches."""

from contextlib import contextmanager
from types import SimpleNamespace


def completion(parsed=None, refusal=None, usage=(120, 80), model="gpt-test"):
    message = SimpleNamespace(parsed=parsed, refusal=refusal, content=None)
    return SimpleNamespace(
        choices=[SimpleNamespace(message=message, finish_reason="stop")],
        usage=SimpleNamespace(prompt_tokens=usage[0], completion_tokens=usage[1],
                              total_tokens=usage[0] + usage[1]),
        model=model,
    )


class FakeStream:
    def __init__(self, events, final):
        self._events = events
        self._final = final

    def __iter__(self):
        for event in self._events:
            if isinstance(event, Exception):
                raise event
            yield event

    def get_final_completion(self):
        return self._final


class FakeCompletions:
    def __init__(self, parse_result=None, parse_error=None, stream_events=None, stream_final=None):
        self.parse_result = parse_result
        self.parse_error = parse_error
        self.stream_events = stream_events or []
        self.stream_final = stream_final
        self.calls = []

    def parse(self, **kwargs):
        self.calls.append(kwargs)
        if self.parse_error:
            raise self.parse_error
        return self.parse_result

    @contextmanager
    def stream(self, **kwargs):
        self.calls.append(kwargs)
        yield FakeStream(self.stream_events, self.stream_final)


class FakeClient:
    def __init__(self, **kwargs):
        self.chat = SimpleNamespace(completions=FakeCompletions(**kwargs))

    @property
    def calls(self):
        return self.chat.completions.calls


def delta(text, parsed):
    return SimpleNamespace(type="content.delta", delta=text, snapshot="", parsed=parsed)


def refusal_delta(text):
    return SimpleNamespace(type="refusal.delta", delta=text, snapshot=text)
