from typing import Dict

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
