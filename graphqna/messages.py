from typing import Any, Dict

DEFAULT_MESSAGES = {
    "not_applicable": (
        "Not applicable: This information is not available in the "
        "{domain_name} knowledge base."
    ),
    "verify_info": (
        "Please verify this information in the {domain_name} documentation "
        "for the most up-to-date details."
    ),
}


def fill_response_messages(
    template: str, domain_name: str, response_templates: Dict[str, str]
) -> str:
    """Put the configured domain messages into a prompt template.

    The result goes through str.format again for {query_text} and {context},
    so braces inside a message are escaped.
    """
    for name, default in DEFAULT_MESSAGES.items():
        message = response_templates.get(name, default).format(
            domain_name=domain_name
        )
        escaped = message.replace("{", "{{").replace("}", "}}")
        template = template.replace("{" + name + "}", escaped)
    return template


def is_not_applicable(answer: str, settings: Any) -> bool:
    """Whether an answer says that the knowledge base has no information.

    The text for that can be changed in the domain config, or translated.
    """
    if "Not applicable:" in answer:
        return True
    answer = " ".join(answer.split()).strip("\"'*_").lower()
    for messages in (settings.response_templates, settings.domain_prompts):
        text = messages.get("not_applicable", "").format(domain_name=settings.domain_name)
        text = " ".join(text.split()).lower()
        if text and answer.startswith(text):
            return True
    return False
