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


def _reply(answer, error=None):
    metadata = {"error": error} if error else {}
    return Response(200, {"answer": answer, "query_time": 1.0, "metadata": metadata})


ADDRESS = "http://10.0.0.5:8000"
SORRY = "Sorry, I couldn't process your question."
NO_ANSWERS = [
    (_reply("Not applicable: This information is not available."), "Not applicable:"),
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
