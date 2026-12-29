from pathlib import Path


STATIC = Path(__file__).resolve().parents[1] / 'axiomant' / 'static'


def read_source(name):
    # Git may check out text files with CRLF on Windows.
    return (STATIC / name).read_text(encoding='utf-8').replace('\r\n', '\n')


def test_composer_styles_blocks_without_replacing_their_text():
    script = read_source('app.js')
    assert 'composerEditor.addLineClass(' in script
    assert "lines[0].startsWith('/')" in script
    assert "composerSource.dispatchEvent(new Event('input'" in script
    assert "composerNativeValue.set.call(composerSource, composerEditor.getValue())" in script
    # Block widgets made the text underneath unreachable by mouse and keyboard.
    assert 'replacedWith' not in script
    assert 'composerEditor.addLineWidget' not in script


def test_composer_does_not_render_a_second_markdown_copy():
    page = read_source('index.html')
    styles = read_source('style.css')
    assert 'id="composerPreview"' not in page
    assert '#composerPreview' not in styles
    assert '.composer-code' in styles
    assert '.composer-quote' in styles


def test_composer_editor_is_packaged_with_its_license():
    root = STATIC / 'vendor' / 'codemirror'
    for name in ('codemirror.js', 'codemirror.css', 'placeholder.js', 'LICENSE', 'NOTICE'):
        assert (root / name).is_file()
    assert 'MIT License' in (root / 'LICENSE').read_text(encoding='utf-8')
    assert 'CodeMirror 5.65.20' in (root / 'NOTICE').read_text(encoding='utf-8')


def test_touch_composer_uses_native_textarea_for_stable_mobile_scrolling():
    script = read_source('app.js')
    assert "const composerTouch = matchMedia('(pointer: coarse)').matches;" in script
    assert 'const composerEditor = composerTouch ? null : CodeMirror.fromTextArea' in script
    assert 'if (composerEditor) {' in script
    assert "composerEditor?.on('change'" in script
    assert "composerEditor?.on('keydown'" in script
