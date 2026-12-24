from pathlib import Path


STATIC = Path(__file__).parents[1] / 'axiomant' / 'static'


def test_composer_replaces_only_complete_code_fences_and_quotes():
    script = (STATIC / 'app.js').read_text()
    assert 'collapsed:true, replacedWith:composerPreviewNode' in script
    assert "text.startsWith('/')" in script
    assert "composerSource.dispatchEvent(new Event('input'" in script
    assert "composerNativeValue.set.call(composerSource, composerEditor.getValue())" in script
    assert 'composerEditor.markText(block.from, block.to' in script
    assert 'composerEditor.addLineWidget' not in script


def test_composer_does_not_render_a_second_markdown_copy():
    page = (STATIC / 'index.html').read_text()
    styles = (STATIC / 'style.css').read_text()
    assert 'id="composerPreview"' not in page
    assert '#composerPreview' not in styles
    assert '.composer-code-preview' in styles
    assert '.composer-quote-preview' in styles


def test_composer_editor_is_packaged_with_its_license():
    root = STATIC / 'vendor' / 'codemirror'
    for name in ('codemirror.js', 'codemirror.css', 'placeholder.js', 'LICENSE', 'NOTICE'):
        assert (root / name).is_file()
    assert 'MIT License' in (root / 'LICENSE').read_text()
    assert 'CodeMirror 5.65.20' in (root / 'NOTICE').read_text()
