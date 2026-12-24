import ast
from pathlib import Path

import pytest

from graphqna.messages import fill_response_messages

ROOT = Path(__file__).resolve().parents[2]
MESSAGES = {
    "not_applicable": "Not applicable: not in the {domain_name} knowledge base.",
    "verify_info": "Please verify this in the {domain_name} documentation.",
}


def _answer_prompt(method):
    """Return the prompt template a retriever passes to fill_response_messages."""
    tree = ast.parse((ROOT / f"graphqna/retrieval/{method}.py").read_text())
    calls = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and getattr(node.func, "id", "") == "fill_response_messages"
    ]
    assert len(calls) == 1, f"{method}.py must fill its answer prompt once"
    settings_args = [ast.unparse(arg) for arg in calls[0].args[1:]]
    assert settings_args == [
        "self.settings.domain_name",
        "self.settings.response_templates",
    ]
    return calls[0].args[0].value


@pytest.mark.parametrize("method", ["vector", "graph", "kg"])
def test_every_answer_prompt_can_be_formatted_for_the_configured_domain(method):
    filled = fill_response_messages(_answer_prompt(method), "Bird Feeders", MESSAGES)
    prompt = filled.format(query_text="What is a perch?", context="A perch is a bar.")
    assert "What is a perch?" in prompt
    assert "A perch is a bar." in prompt
    assert '"Not applicable: not in the Bird Feeders knowledge base."' in prompt
    assert '"Please verify this in the Bird Feeders documentation."' in prompt


def test_braces_in_a_domain_name_do_not_break_the_prompt():
    filled = fill_response_messages(
        '{context} {query_text} "{not_applicable}"', "C{pp}", MESSAGES
    )
    prompt = filled.format(query_text="q", context="c")
    assert prompt == 'c q "Not applicable: not in the C{pp} knowledge base."'


def test_a_domain_config_without_a_message_gets_the_default():
    filled = fill_response_messages(
        "{not_applicable} {verify_info}", "Birds", {"not_applicable": "No."}
    )
    assert filled == (
        "No. Please verify this information in the Birds documentation "
        "for the most up-to-date details."
    )
