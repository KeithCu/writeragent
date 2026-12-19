# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
"""Smolagents few-shot example blocks (Action/Observation) used at runtime.

- **librarian** — onboarding (`reply_to_user`; leave with ``switch_to_document_mode=true``).
- **brainstorming** — design exploration (`reply_to_user`, `brainstorming_save_design_spec`; leave with ``brainstorming_finished=true``).
- **writing_plan** — document section drafting (`reply_to_user`, `writing_plan_write_section`).
- **deep_research** — multi-step web research + `apply_content` (`reply_to_user`, `deep_research_search_web`).
- **web_research** — web sub-agent (`final_answer`; ``web_search``, ``visit_webpage``, ``read_page``, ``find_in_page``).
- **ppt-master** — venv PPT-Master agent (`ppt_master_finished`).
- **``*:python``** — outer python agent: venv demo (`python_run_script` + ``sp.prime``), footnotes via
  ``python_delegate_domains``, and a ring of shapes (``python_delegate_domains`` whose task tells the inner
  agent to place circles with one script for-loop over ``wa.shape.upsert``, then finish).
- **``domain_tools:shapes``** — inner agent after that hop: one ``python_run_script`` with the for-loop, then
  ``workflow_finished``. Not the outer ``*:python`` block (that block calls ``python_delegate_domains``, which
  the inner list does not include).
- **``*:images``** — edit selected image via ``image_generate(source_image='selection')``.
- **``document_research:*``** — document exploration and search (`workflow_finished`).
- **All other keys** — shared delegate demo (`workflow_finished`).
"""

from __future__ import annotations

import logging

log = logging.getLogger(__name__)

# WriterAgent owns this block because the finish tool name (workflow_finished) is ours.
# Agents get this block in place of the vendored default examples in plugin/contrib/smolagents/toolcalling_agent_prompts.py.
DELEGATE_GENERIC_EXAMPLES_BLOCK = """The manager's real task is in the user message below; this example only shows the Action/Observation call format (use the actual tool names listed for you, not the placeholder).

Action:
{
  "name": "example_tool",
  "arguments": {"arg": "value"}
}
Observation: {"status": "ok", "result": "..."}

Action:
{
  "name": "workflow_finished",
  "arguments": {"answer": "Summary of what was done or found."}
}
"""

LIBRARIAN_EXAMPLES = """Task: User confirmed they want to be called Joe after the librarian asked "Would you like me to call you Joe?"

Action:
{
  "name": "memory_upsert",
  "arguments": {"key": "name", "content": "Joe"}
}
Observation: {"status": "ok"}

Action:
{
  "name": "reply_to_user",
  "arguments": {"answer": "Great, Joe! Would you like to learn more about WriterAgent?"}
}
Observation: {"status": "ok"}

Task: User said they want to work on a spreadsheet now.

Action:
{
  "name": "reply_to_user",
  "arguments": {"answer": "Sounds good — switching you to the document assistant.", "switch_to_document_mode": true}
}
Observation: {"status": "switch_mode"}

"""

BRAINSTORMING_EXAMPLES = """Task: "Brainstorm a one-page project-status memo for the leadership team."

Action:
{
  "name": "get_tree",
  "arguments": {}
}
Observation: {"status": "ok", "tree": "..."}

Action:
{
  "name": "reply_to_user",
  "arguments": {"answer": "<p>What decision or update matters most to leadership in this memo — schedule status, budget variance, or blockers needing approval?</p>"}
}
Observation: {"status": "ok"}

Task: "Schedule status and any blockers needing approval. Keep it concise."

Action:
{
  "name": "reply_to_user",
  "arguments": {"answer": "<p><strong>Recommended:</strong> a one-page summary led by status and decisions needed.</p><ul><li><strong>Recommended — executive memo:</strong> TL;DR headline, milestone table, and blocker list with owner/ask; fastest to scan.</li><li><strong>Narrative update:</strong> short prose paragraphs; better for nuance, slower for executives.</li><li><strong>Full status deck:</strong> covers background and metrics in depth; out of scope for one page.</li></ul><p>Does the recommended executive-memo format work for you?</p>"}
}
Observation: {"status": "ok"}

Action:
{
  "name": "reply_to_user",
  "arguments": {"answer": "<h2>Outline / Sections</h2><p>Three parts: (1) headline status and key dates, (2) milestone table (on track / at risk), (3) blockers with owner and decision needed.</p><p>Does this outline section look right so far?</p>"}
}
Observation: {"status": "ok"}

Action:
{
  "name": "reply_to_user",
  "arguments": {"answer": "<p>Self-review: I removed a vague TBD on next-quarter goals and tightened the review criteria before saving.</p>"}
}
Observation: {"status": "ok"}

Action:
{
  "name": "brainstorming_save_design_spec",
  "arguments": {
    "content": ["<h1>Design: Project-Status Memo</h1>", "<h2>Goals</h2>", "<ul><li>Give leadership schedule status and blocker decisions on one page</li></ul>", "<h2>Audience &amp; Purpose</h2>", "<p>Executives scanning in under two minutes to unblock at-risk items.</p>", "<h2>Outline / Sections</h2>", "<ul><li>Headline status and key dates</li><li>Milestone table (on track / at risk)</li><li>Blockers with owner and decision needed</li></ul>", "<h2>Review Criteria</h2>", "<ul><li>Fits on one page</li><li>Every blocker names an owner and a concrete ask</li></ul>"],
    "target": "end"
  }
}
Observation: {"status": "ok"}

Action:
{
  "name": "reply_to_user",
  "arguments": {"answer": "<p>I've saved the design spec at the end of your document. Please read it there and tell me if you want any changes before drafting.</p>"}
}
Observation: {"status": "ok"}

Action:
{
  "name": "reply_to_user",
  "arguments": {"answer": "<p>Spec saved at the end of your document. Ready to draft when you are.</p>", "brainstorming_finished": true, "spec_saved": true}
}
Observation: {"status": "finished"}


"""

WRITING_PLAN_EXAMPLES = """Task: "Write a short article about LibreOffice history."

Action:
{
  "name": "reply_to_user",
  "arguments": {"answer": "<p>I will help you write a short article. Here is a proposed Writing Plan/Outline:</p><ol><li><strong>Section 1: Origin and Fork</strong> (covering the OOo history)</li><li><strong>Section 2: The Document Foundation era</strong></li><li><strong>Section 3: Community growth and modern status</strong></li></ol><p>Does this outline look good to start writing?</p>"}
}
Observation: {"status": "ok"}

Task: "Yes, start writing."

Action:
{
  "name": "writing_plan_write_section",
  "arguments": {
    "content": ["<h2>Section 1: Origin and Fork</h2>", "<p>LibreOffice was forked from OpenOffice.org in 2010 due to concerns over Oracle's acquisition of Sun Microsystems.</p>"],
    "target": "end"
  }
}
Observation: {"status": "ok"}

Action:
{
  "name": "reply_to_user",
  "arguments": {"answer": "<p>I've written Section 1 (Origin and Fork). Should I proceed to Section 2 (TDF Era)?</p>"}
}
Observation: {"status": "ok"}

Task: "Go ahead"

Action:
{
  "name": "writing_plan_write_section",
  "arguments": {
    "content": ["<h2>Section 2: TDF Era</h2>", "<p>The Document Foundation was created to host and guide the development of LibreOffice in a community-driven manner.</p>"],
    "target": "end"
  }
}
Observation: {"status": "ok"}

Action:
{
  "name": "reply_to_user",
  "arguments": {"answer": "<p>Writing plan execution completed. Sections 1 & 2 have been successfully drafted in the document.</p>", "writing_plan_finished": true}
}
Observation: {"status": "finished"}

"""

# Specialized domain python (Writer/Calc/Draw): teach venv script shape + pre-imported np/sp/pd.
PYTHON_SPECIALIZED_EXAMPLES = """Task: "Calculate prime numbers from the 1010th prime to the 1020th prime as a NumPy array."

Action:
{
  "name": "python_run_script",
  "arguments": {"code": "low, high = sp.prime(1010), sp.prime(1020)\\nresult = np.array(sp.primerange(low, high + 1))\\n"}
}
Observation: {"status": "ok", "result": [8017, 8039, 8053, 8059, 8069, 8081, 8087, 8089, 8093, 8101, 8111], "stdout": "", "stderr": ""}

Action:
{
  "name": "workflow_finished",
  "arguments": {"answer": "I have successfully calculated the prime numbers and stored them in the `result` variable as a NumPy array. The values are: [8017, 8039, 8053, 8059, 8069, 8081, 8087, 8089, 8093, 8101, 8111]."}
}

Task: "Add a footnote after the sentence about revenue."

Action:
{
  "name": "python_delegate_domains",
  "arguments": {"domains": ["footnotes"], "task": "Insert a footnote after the sentence about revenue with the source citation."}
}
Observation: {"status": "ok", "domains": ["footnotes"], "result": "Inserted the footnote."}

Action:
{
  "name": "workflow_finished",
  "arguments": {"answer": "Added the footnote via the footnotes domain."}
}

Task: "Use python to place a ring of 8 blue circles."

Action:
{
  "name": "python_delegate_domains",
  "arguments": {"domains": ["shapes"], "task": "Place a ring of 8 blue circles with one python_run_script. import writeragent as wa and use a Python for-loop that calls wa.shape.upsert for each circle. Page-scale absolute positions in HMM (1/100 mm). Origin is the top-left of the page, not (0,0) as a center. Page center about (10500, 14000), radius 7000 HMM, each circle 1600 HMM across, fill blue. Do not call a per-shape LLM tool."}
}
Observation: {"status": "ok", "domains": ["shapes"], "result": "Placed 8 blue circles in a ring."}

Action:
{
  "name": "workflow_finished",
  "arguments": {"answer": "Placed a ring of 8 blue circles via the shapes domain."}
}
"""

# Inner agent after python_delegate_domains(domains=["shapes"]).
# One script loops the allowlisted shape API; per-shape LLM tools are not on this list.
INNER_SHAPES_SCRIPT_EXAMPLES = """Task: "Place a ring of 8 blue circles. Page-scale absolute positions in HMM (1/100 mm). Origin is the top-left of the page, not (0,0). Center about (10500, 14000), radius 7000 HMM, each circle 1600 HMM across, fill blue. Use one script for-loop."

Action:
{
  "name": "python_run_script",
  "arguments": {"code": "import writeragent as wa\\ncx, cy, r, d = 10500, 14000, 7000, 1600\\nangles = np.linspace(0, 2 * np.pi, 8, endpoint=False)\\nfor a in angles:\\n    wa.shape.upsert('create', shape_type='ellipse', x=int(cx + np.cos(a) * r - d / 2), y=int(cy + np.sin(a) * r - d / 2), width=d, height=d, fill_color='blue')\\nresult = 'placed 8'\\n"}
}
Observation: {"status": "ok", "result": "placed 8", "stdout": "", "stderr": ""}

Action:
{
  "name": "workflow_finished",
  "arguments": {"answer": "Placed a ring of 8 blue circles with one script looping wa.shape.upsert."}
}
"""


# Images specialist: edit-in-place uses image_generate(source_image='selection')
# → selection b64 → img2img → replace_graphic_source. A delete + prompt-only
# generate creates a new graphic and skips that path.
IMAGES_SPECIALIZED_EXAMPLES = """Task: "Make it look like a wizard"

Action:
{
  "name": "image_generate",
  "arguments": {"prompt": "make it look like a wizard", "source_image": "selection"}
}
Observation: {"status": "ok", "message": "Image edited in place."}

Action:
{
  "name": "workflow_finished",
  "arguments": {"answer": "Updated the selected image in place so it looks like a wizard."}
}

Task: "Generate a tabby cat"

Action:
{
  "name": "image_generate",
  "arguments": {"prompt": "a tabby cat"}
}
Observation: {"status": "ok", "message": "Image generated successfully."}

Action:
{
  "name": "workflow_finished",
  "arguments": {"answer": "Inserted a new tabby cat image."}
}
"""


PPT_MASTER_EXAMPLES = """Task: "Export my ppt-master project at ~/projects/demo to this deck."

Action:
{
  "name": "validate_ppt_master_project",
  "arguments": {"project_path": "/home/user/projects/demo"}
}
Observation: {"status": "ok", "has_svg": true}

Action:
{
  "name": "export_presentation_project",
  "arguments": {"project_path": "/home/user/projects/demo"}
}
Observation: {"status": "ok", "slides": 5}

Action:
{
  "name": "ppt_master_finished",
  "arguments": {"message": "<p>Exported 5 slides as native Impress shapes.</p>"}
}
Observation: {"status": "finished"}


"""

DEEP_RESEARCH_EXAMPLES = """Task: "Research recent advances in solid-state batteries and add a summary to my document."

Action:
{
  "name": "deep_research_search_web",
  "arguments": {"query": "solid-state battery commercialization advances 2024 2025"}
}
Observation: {"status": "ok", "result": "Plain text report with findings..."}

Action:
{
  "name": "apply_content",
  "arguments": {
    "content": ["<h1>Solid-State Batteries</h1>", "<p>Summary paragraph...</p>", "<ul><li>Key finding one</li></ul>"],
    "target": "end"
  }
}
Observation: {"status": "ok"}

Action:
{
  "name": "reply_to_user",
  "arguments": {"answer": "<p>I completed deep web research on solid-state batteries and appended a formatted summary to the end of your document.</p>"}
}
Observation: {"status": "ok"}

"""


WEB_RESEARCH_EXAMPLES = """Task: "When was Python 3.13 released and what are its main highlights?"

Action:
{
  "name": "web_search",
  "arguments": {"query": "Python 3.13 release date highlights", "recency": "any"}
}
Observation: <h2>Search Results</h2><a href="https://docs.python.org/3/whatsnew/3.13.html">What's New In Python 3.13</a> <a href="https://www.python.org/downloads/">Download Python</a>

Action:
{
  "name": "visit_webpage",
  "arguments": {"urls": ["https://docs.python.org/3/whatsnew/3.13.html", "https://www.python.org/downloads/"]}
}
Observation: URL: https://docs.python.org/3/whatsnew/3.13.html
Part 1 of 4 (21840 characters in total). read_page(url, part) returns another part; find_in_page(url, text) shows where a phrase appears.

What's New In Python 3.13 ...

URL: https://www.python.org/downloads/

Active Python Releases ...

Action:
{
  "name": "find_in_page",
  "arguments": {"url": "https://docs.python.org/3/whatsnew/3.13.html", "text": "released on"}
}
Observation: 1 match(es) for "released on" in https://docs.python.org/3/whatsnew/3.13.html
Part 1: …Python 3.13.0 was released on October 7, 2024…

Action:
{
  "name": "final_answer",
  "arguments": "Python 3.13 was released on October 7, 2024 (docs.python.org/3/whatsnew/3.13.html)."
}
"""


WEB_RESEARCH_SINGLE_EXAMPLES = """Task: "When was Python 3.13 released and what are its main highlights?"

Action:
{
  "name": "web_search",
  "arguments": {"query": "Python 3.13 release date highlights", "recency": "any"}
}
Observation: <h2>Search Results</h2><a href="https://docs.python.org/3/whatsnew/3.13.html">What's New In Python 3.13</a> <a href="https://www.python.org/downloads/">Download Python</a>

Action:
{
  "name": "visit_webpage",
  "arguments": {"url": "https://docs.python.org/3/whatsnew/3.13.html"}
}
Observation: URL: https://docs.python.org/3/whatsnew/3.13.html
Part 1 of 4 (21840 characters in total). read_page(url, part) returns another part; find_in_page(url, text) shows where a phrase appears.

What's New In Python 3.13 ...

Action:
{
  "name": "find_in_page",
  "arguments": {"url": "https://docs.python.org/3/whatsnew/3.13.html", "text": "released on"}
}
Observation: 1 match(es) for "released on" in https://docs.python.org/3/whatsnew/3.13.html
Part 1: …Python 3.13.0 was released on October 7, 2024…

Action:
{
  "name": "final_answer",
  "arguments": "Python 3.13 was released on October 7, 2024 (docs.python.org/3/whatsnew/3.13.html)."
}
"""


_EXACT_EXAMPLES: dict[str, str] = {
    "librarian": LIBRARIAN_EXAMPLES,
    "brainstorming": BRAINSTORMING_EXAMPLES,
    "writing_plan": WRITING_PLAN_EXAMPLES,
    "deep_research": DEEP_RESEARCH_EXAMPLES,
    "ppt-master": PPT_MASTER_EXAMPLES,
    "domain_tools:shapes": INNER_SHAPES_SCRIPT_EXAMPLES,
}


def get_examples_block(key: str) -> str:
    """Return the few-shot block for *key*.

    Specialized keys (``writer:shapes``, ``document_research:calc``, …) share
    ``DELEGATE_GENERIC_EXAMPLES_BLOCK`` so the DONE tool is always
    ``workflow_finished``. Keys ending in ``:python`` use
    ``PYTHON_SPECIALIZED_EXAMPLES`` (outer agent). ``domain_tools:shapes`` uses
    ``INNER_SHAPES_SCRIPT_EXAMPLES`` (inner agent after ``python_delegate_domains``).
    Keys ending in ``:images`` use ``IMAGES_SPECIALIZED_EXAMPLES``.
    """
    if key == "web_research":
        from plugin.chatbot import web_pages

        return WEB_RESEARCH_EXAMPLES if web_pages.PARALLEL_WEB_FETCH else WEB_RESEARCH_SINGLE_EXAMPLES
    if key in _EXACT_EXAMPLES:
        return _EXACT_EXAMPLES[key]
    if key.endswith(":python"):
        return PYTHON_SPECIALIZED_EXAMPLES
    if key.endswith(":images"):
        return IMAGES_SPECIALIZED_EXAMPLES
    if ":" not in key:
        log.warning("Unknown smol examples key %r; falling back to generic delegate demo", key)
    return DELEGATE_GENERIC_EXAMPLES_BLOCK
