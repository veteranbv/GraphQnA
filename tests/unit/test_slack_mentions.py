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
    def __init__(self):
        self.posted = []

    def conversations_info(self, channel):
        return {"channel": {"name": "general"}}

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
    monkeypatch.setenv("SLACK_MONITORED_CHANNELS", "general")
    spec = importlib.util.spec_from_file_location(
        "slack_bot_under_test", ROOT / "graphqna/api/slack_bot.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.asked = []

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
