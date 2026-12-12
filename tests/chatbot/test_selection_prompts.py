# WriterAgent - pure-string rewrite prompt and scaffolding helpers

from plugin.chatbot.selection_prompts import (
    build_rewrite_prompt,
    strip_echoed_edit_scaffolding,
)


def test_strip_echoed_edit_scaffolding_removes_completion_markers():
    raw = "Fixed text\nEND OF DOCUMENT"
    assert strip_echoed_edit_scaffolding(raw) == "Fixed text"
    assert strip_echoed_edit_scaffolding("EDITED VERSION:\nHello") == "Hello"


def test_build_rewrite_prompt_formats_instructions_and_text():
    prompt = build_rewrite_prompt("Original body.", "Make it concise.")
    assert "Instructions: Make it concise." in prompt
    assert "Text to rewrite:\nOriginal body." in prompt
