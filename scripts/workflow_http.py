"""Public Fleet chat request and event decoding shared by workflow suites."""

import json


def chat_payload(prompt):
    return {"messages": [{"role": "user", "parts": [{"type": "text", "text": prompt}]}]}


def chat_frames(body):
    return [
        json.loads(line[6:]) for line in body.splitlines() if line.startswith("data: {")
    ]


def message_text(message):
    return "".join(p["text"] for p in message["parts"] if p["type"] == "text")
