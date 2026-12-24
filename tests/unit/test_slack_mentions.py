import importlib.util
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]
BOT = SimpleNamespace(bot_user_id="U0BOT")


class App:
    """Stands in for the Slack app and leaves the handlers as they are."""

    def __init__(self, **kwargs):
        pass

    def event(self, *args, **kwargs):
        return lambda handler: handler

    action = view = event


class Client:
    def __init__(self, channel="general"):
        self.posted = []
        self.channel = channel

    def conversations_info(self, channel):
        return {"channel": {"name": self.channel}}

    def chat_postMessage(self, **message):
        self.posted.append(message)


@pytest.fixture
def bot(monkeypatch):
    modules = {
        "slack_bolt": {"App": App},
        "slack_bolt.adapter": {},
        "slack_bolt.adapter.socket_mode": {"SocketModeHandler": object},
        "requests": {},
    }
    for name, attributes in modules.items():
        module = ModuleType(name)
        vars(module).update(attributes)
        monkeypatch.setitem(sys.modules, name, module)
    monkeypatch.setattr("dotenv.load_dotenv", lambda *args, **kwargs: False)
    monkeypatch.setenv("SLACK_MONITORED_CHANNELS", "general,ask")
    monkeypatch.setenv("SLACK_ALWAYS_RESPOND_CHANNELS", "ask")
    spec = importlib.util.spec_from_file_location(
        "slack_bot_under_test", ROOT / "graphqna/api/slack_bot.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.asked = []
    module.query_api = module.query_graphqna

    def answer(question, method="graphrag"):
        module.asked.append(question)
        return {"answer": "yes", "retrieval_method": method, "query_time": 1.0}

    monkeypatch.setattr(module, "query_graphqna", answer)
    return module


def _event(text, channel_type="channel"):
    return {"text": text, "channel": "C1", "ts": "1.0", "channel_type": channel_type}


@pytest.mark.parametrize("mention", ["<@U0BOT>", "<@U0BOT|graphqna>"])
def test_a_mention_in_a_monitored_channel_is_answered_once(bot, mention):
    client = Client()
    event = _event(f"{mention} what is a chunk?")
    bot.handle_app_mention(event, None, client)
    bot.handle_all_messages(event, None, client, BOT)
    assert len(bot.asked) == 1
    assert len([message for message in client.posted if "blocks" in message]) == 1


@pytest.mark.parametrize(
    "text", ["what is a chunk?", "<@U0ANN> what is a chunk?", "<@U0BOT2> hello?"]
)
def test_other_messages_in_a_monitored_channel_are_still_answered(bot, text):
    client = Client()
    bot.handle_all_messages(_event(text), None, client, BOT)
    assert bot.asked == [text]
    assert len(client.posted) == 1


def test_a_direct_message_that_mentions_the_bot_is_still_answered(bot):
    """Slack sends no app_mention event for a direct message."""
    said = []
    say = lambda *args, **kwargs: said.append(kwargs)  # noqa: E731
    bot.handle_all_messages(_event("<@U0BOT> hello?", "im"), say, Client(), BOT)
    assert len(bot.asked) == 1


@pytest.mark.parametrize(
    "subtype", ["channel_join", "channel_topic", "channel_name", "message_changed"]
)
@pytest.mark.parametrize("channel_type", ["channel", "im"])
def test_notices_from_slack_are_not_questions(bot, subtype, channel_type):
    client = Client("ask")
    event = {**_event("<@U1> has joined the channel", channel_type), "subtype": subtype}
    bot.handle_all_messages(event, None, client, BOT)
    assert bot.asked == client.posted == []


@pytest.mark.parametrize("subtype", ["file_share", "me_message", "thread_broadcast"])
def test_other_messages_by_people_are_questions(bot, subtype):
    client = Client()
    event = {**_event("what is in this file?"), "subtype": subtype}
    bot.handle_all_messages(event, None, client, BOT)
    assert len(client.posted) == 1


class Response:
    def __init__(self, status_code, body):
        self.status_code, self.text, self.body = status_code, str(body), body

    def json(self):
        return self.body


def _reply(answer, **metadata):
    return Response(200, {"answer": answer, "query_time": 1.0, "metadata": metadata})


ADDRESS = "http://10.0.0.5:8000"
SORRY = "Sorry, I couldn't process your question."
NO_ANSWERS = [
    (_reply("Not applicable: This information is not available."), "Not applicable:"),
    (_reply("Das steht nicht darin.", not_applicable=True), "Das steht nicht darin."),
    (_reply("I don't have enough information."), "I'm not entirely sure about this"),
    (_reply(f"Error: no index at {ADDRESS}", error=f"no index at {ADDRESS}"), SORRY),
    (Response(500, ADDRESS), SORRY),
    (ConnectionError(f"no connection to {ADDRESS}"), SORRY),
]


def _api(bot, monkeypatch, reply):
    def post(url, **kwargs):
        if isinstance(reply, Exception):
            raise reply
        return reply

    monkeypatch.setattr(bot.requests, "post", post, raising=False)
    monkeypatch.setattr(bot, "query_graphqna", bot.query_api)


@pytest.mark.parametrize("reply, shown", NO_ANSWERS)
def test_the_bot_only_speaks_with_an_answer(bot, monkeypatch, reply, shown):
    _api(bot, monkeypatch, reply)
    client = Client()
    bot.handle_all_messages(_event("who wants lunch?"), None, client, BOT)
    assert client.posted == []


@pytest.mark.parametrize("reply, shown", NO_ANSWERS)
def test_an_always_respond_channel_always_gets_a_reply(bot, monkeypatch, reply, shown):
    _api(bot, monkeypatch, reply)
    client = Client("ask")
    bot.handle_all_messages(_event("who wants lunch?"), None, client, BOT)
    [message] = client.posted
    assert message["blocks"][0]["text"]["text"].startswith(f"*Answer:*\n{shown}")
    assert ADDRESS not in str(message)


def test_an_answer_from_the_api_is_posted(bot, monkeypatch):
    _api(bot, monkeypatch, _reply("A chunk is part of a document."))
    client = Client()
    bot.handle_all_messages(_event("what is a chunk?"), None, client, BOT)
    assert "A chunk is part of a document." in str(client.posted)


class StrictClient(Client):
    """Refuses what Slack refuses."""

    def chat_postMessage(self, channel, text="", blocks=(), **message):
        for block in blocks:
            if block["type"] == "section" and not 1 <= len(block["text"]["text"]) <= 3000:
                raise ValueError("invalid_blocks")
        if not channel.startswith(("C", "D", "U")):
            raise ValueError("channel_not_found")
        super().chat_postMessage(channel=channel, text=text, blocks=blocks, **message)


def _shown(messages):
    sections = [b["text"]["text"] for m in messages for b in m.get("blocks", ()) if b["type"] == "section"]
    return " ".join(sections).split()


@pytest.mark.parametrize("way", ["mention", "channel", "im"])
@pytest.mark.parametrize("words, messages", [(100, 1), (900, 3), (3000, 10)])
def test_a_long_answer_arrives_complete(bot, monkeypatch, way, words, messages):
    """Slack refused the whole message, and the user only saw "Thinking about"."""
    answer = " ".join(f"word{i}" for i in range(words))
    monkeypatch.setattr(bot, "query_graphqna", lambda question: {"answer": answer})
    client = StrictClient()
    if way == "mention":
        bot.handle_app_mention(_event("<@U0BOT> what is a chunk?"), None, client)
    else:
        say = lambda text="", **message: client.chat_postMessage("D1", text, **message)  # noqa: E731
        bot.handle_all_messages(_event("what is a chunk?", way), say, client, BOT)
    posted = [message for message in client.posted if message["blocks"]]
    assert _shown(posted) == ["*Answer:*", *answer.split()]
    assert len(posted) == messages
    # Only the last message has the buttons, and all of them are in the thread
    assert ["actions" in str(message) for message in posted] == [False] * (messages - 1) + [True]
    assert {message.get("thread_ts") for message in posted} == {None if way == "im" else "1.0"}


@pytest.mark.parametrize(
    "text, parts",
    [
        ("a" * 2800, ["a" * 2800]),
        ("a" * 2801, ["a" * 2800, "a"]),
        ("a" * 2000 + "\n\nb\nc d" + "e" * 900, ["a" * 2000, "b\nc d" + "e" * 900]),
        ("a" * 2000 + "\n  b c" + "e" * 900, ["a" * 2000, "  b c" + "e" * 900]),
        ("a" * 2000 + " b" + "e" * 900, ["a" * 2000, "b" + "e" * 900]),
        ("a\n\n" + "b" * 2900, ["a\n\n" + "b" * 2797, "b" * 103]),
    ],
)
def test_a_text_is_split_where_it_hurts_least(bot, text, parts):
    assert bot.split_text(text) == parts


@pytest.mark.parametrize("place", [{"thread_ts": "1.0"}, {}])
def test_the_thanks_for_feedback_go_to_the_right_place(bot, place):
    client = StrictClient()
    say = lambda text, **message: client.chat_postMessage("C1", text, **message)  # noqa: E731
    body = {"user": {"id": "U0ANN", "name": "ann"}, "message": {"ts": "2.0", **place}, "trigger_id": "t"}

    bot.handle_helpful_feedback(lambda: None, body, say)
    bot.handle_not_helpful_feedback(lambda: None, body, say, client)  # The client has no views_open
    assert [message["thread_ts"] for message in client.posted] == [place.get("thread_ts")] * 2

    view = {"state": {"values": {"feedback_input": {"feedback_text": {"value": "Too long"}}}}}
    bot.handle_feedback_submission(lambda: None, body, view, None, client)
    assert client.posted[2]["channel"] == "U0ANN"


@pytest.mark.parametrize("way", ["mention", "channel"])
@pytest.mark.parametrize("broken", [0, 1, 2])
def test_only_the_part_that_failed_is_sent_again(bot, monkeypatch, way, broken):
    answer = " ".join(f"word{i}" for i in range(900))
    monkeypatch.setattr(bot, "query_graphqna", lambda question: {"answer": answer})
    client = StrictClient()
    send, calls = client.chat_postMessage, []

    def flaky(**message):
        if message.get("blocks"):
            calls.append(message)
            if len(calls) == broken + 1:
                raise ConnectionError("timeout")
        send(**message)

    client.chat_postMessage = flaky
    say = lambda **message: send(channel="C1", **message)  # noqa: E731
    if way == "mention":
        bot.handle_app_mention(_event("<@U0BOT> what is a chunk?"), say, client)
        client.posted.pop(0)  # Thinking about
    else:
        bot.handle_all_messages(_event("what is a chunk?"), say, client, BOT)
    parts = [message["text"] or " ".join(_shown([message])) for message in client.posted]
    assert " ".join(parts).split() == ["*Answer:*", *answer.split()]
    assert len(parts) == 3
    assert {message["thread_ts"] for message in client.posted} == {"1.0"}


def test_a_channel_that_cannot_be_reached_is_only_logged(bot):
    client = Client()
    client.chat_postMessage = lambda **message: 1 / 0
    bot.handle_all_messages(_event("what is a chunk?"), None, client, BOT)
    assert bot.asked == ["what is a chunk?"]
