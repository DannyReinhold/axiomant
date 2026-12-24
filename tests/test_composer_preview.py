from axiomant.web_markdown import markdown_nodes


def test_markdown_preview_supports_inline_code_fences_and_quotes():
    assert ['code', 'world'] in markdown_nodes('Hello `world`')
    assert ['pre', 'print("hi")\n'] in markdown_nodes('```python\nprint("hi")\n```')
    nodes = markdown_nodes('> quoted text')
    assert nodes[0][0] == 'blockquote'
    assert ['text', 'quoted text'] in nodes


def test_markdown_preview_never_emits_raw_html():
    nodes = markdown_nodes('<img src=x onerror=alert(1)> `code`')
    assert all(node[0] not in ('img', 'script', 'iframe') for node in nodes)
    assert ['text', '<img src=x onerror=alert(1)> '] in nodes


def test_markdown_preview_handles_empty_input():
    assert markdown_nodes('') == []
