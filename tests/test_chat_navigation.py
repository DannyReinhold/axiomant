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
