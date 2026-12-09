"""Read a server's "request is longer than the context window" rejection.

vLLM and SGLang refuse a request with HTTP 400 when the prompt plus the
requested output (`max_tokens`) exceeds the model's context window, and say
how many tokens the prompt really had, counted with the model's own tokenizer.
A benchmark that counts with another tokenizer can use that figure to fit the
request and send it again, instead of losing the sample.
"""

import re

_MAX = re.compile(r"maximum context length (?:is|of) (\d+)", re.IGNORECASE)
_INPUT = (
    # SGLang: "... You requested a total of N tokens: A tokens from the input messages and B ..."
    re.compile(r"(\d+) tokens from the input", re.IGNORECASE),
    # vLLM: "... you requested N tokens (A in the messages, B in the completion)."
    re.compile(r"\((\d+) in the messages", re.IGNORECASE),
    # vLLM (newer): "... your request has A input tokens ..."
    re.compile(r"request has (\d+) input tokens", re.IGNORECASE),
)


def parse_context_overflow(text):
    """(context window, prompt tokens) from the rejection text, or None.

    None when the text is not a context-length rejection or does not say both
    numbers; the caller then treats the error as it would any other.
    """
    if not text:
        return None
    window = _MAX.search(text)
    if not window:
        return None
    for pattern in _INPUT:
        prompt = pattern.search(text)
        if prompt:
            return int(window.group(1)), int(prompt.group(1))
    return None
