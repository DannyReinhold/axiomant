import re

from test_composer_preview import read_source


def test_static_element_ids_used_by_scripts_exist():
    page = read_source('index.html')
    ids = re.findall(r'\bid="([^"]+)"', page)
    assert len(ids) == len(set(ids))
    for script in ('app.js', 'compact.js', 'references.js', 'voice.js'):
        used = set(re.findall(r"\$\('([^']+)'\)", read_source(script)))
        assert used <= set(ids), script


def test_new_chat_draft_does_not_depend_on_the_project():
    assert "const draftKey = () => id || 'new';" in read_source('app.js')


def test_chat_actions_are_separate_from_permissions():
    script = read_source('app.js')
    assert "openPanel('Manage chat'" not in script
    assert 'Permanently delete' not in script
    assert "$('edit').onclick = () => $('shield').click();" in script


def test_streaming_details_keep_their_scroll_position_and_open_state():
    import shutil
    import subprocess

    node = shutil.which('node')
    if not node:
        return  # The repository's browser checks are optional on minimal CI images.
    script = read_source('app.js')
    start = script.index('function updateMessage(old, item) {')
    end = script.index('\nfunction message(item) {', start)
    update = script[start:end]
    # Exercise the real function with a small DOM: changing textContent must
    # not replace the scrolling element, and only a reader at the bottom follows.
    harness = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync(0, 'utf8');
const context = {console};
vm.createContext(context);
vm.runInContext(source + `\nthis.updateMessage = updateMessage;`, context);
const summary = {textContent: '', classList: {toggle() {}}};
const body = {
  textContent: 'line\n'.repeat(100), scrollTop: 250, scrollHeight: 1000, clientHeight: 100,
};
const details = {tagName: 'DETAILS', children: [summary, body], open: true};
context.updateMessage(details, {text: body.textContent + 'new token', label: 'Reasoning'});
assert.equal(details.children[1], body);
assert.equal(body.scrollTop, 250);
assert.equal(details.open, true);
assert.ok(body.textContent.endsWith('new token'));
body.scrollTop = body.scrollHeight - body.clientHeight;
context.updateMessage(details, {text: body.textContent + '\nnext token', label: 'Reasoning'});
assert.equal(body.scrollTop, body.scrollHeight);
details.open = false;
context.updateMessage(details, {text: body.textContent + '\nclosed', label: 'Reasoning'});
assert.equal(details.open, false);
assert.ok(body.textContent.endsWith('closed'));
"""
    result = subprocess.run([node, '-e', harness], input=update, text=True,
                            capture_output=True, check=False)
    assert result.returncode == 0, result.stderr
    # Keep the render path tied to the in-place updater, not a replacement.
    assert "collapsible && old?.tagName === 'DETAILS'" in script
    assert 'updateMessage(old, item);' in script
