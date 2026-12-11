"""Install this example package, then configure agentwork_example_tools:register."""

from agentwork.tools import Tool, obj, string


def register(registry):
    registry.register(Tool(
        name="count_text",
        description="Count characters and whitespace-separated words in text.",
        parameters=obj({"text": string(maxLength=100000)}, ("text",)),
        handler=lambda ctx, text: {"characters": len(text), "words": len(text.split())},
    ))
