from pathlib import Path

from test_composer_preview import read_source


def test_workspace_assets_are_packaged_and_served():
    page = read_source('index.html')
    assert '/workspace.js' in page
    assert '/workspace-boot.js' in page
    assert '<script>' not in page
    assert '/themes.css' in page
    assert 'id="chatSidebar"' in page
    assert 'id="commandSidebar"' in page
    assert 'id="theme"' in page
    web = Path('axiomant/web.py').read_text(encoding='utf-8')
    assert '"workspace.js"' in web and '"workspace-boot.js"' in web and '"themes.css"' in web


def test_workspace_offers_multiple_themes_including_retro():
    script = read_source('workspace.js')
    styles = read_source('themes.css')
    for theme in ('obsidian', 'mint', 'paper', 'midnight', 'solarized', 'telekolleg'):
        assert f"['{theme}'" in script
        assert f'data-theme="{theme}"' in styles
    assert 'Telekolleg Retro' in script
    assert '--font-body: "Courier New"' in styles
    assert 'background-size: 28px 28px' in styles


def test_workspace_preferences_are_browser_local_and_validated():
    script = read_source('workspace.js')
    assert "localStorage.getItem('axiomant.ui.' + key)" in script
    assert "localStorage.setItem('axiomant.ui.' + key, value)" in script
    assert 'workspaceTheme(name)' in script
    assert "? name : 'obsidian'" in script
    assert "localStorage.setItem('axiomant.ui.theme'" not in script
    assert 'fetch(' not in script


def test_desktop_chat_uses_available_width_and_panels_can_be_hidden():
    styles = read_source('themes.css')
    assert '--chat-width: min(1120px, 94%)' in styles
    assert '@media (min-width: 1500px)' in styles
    assert 'body.chats-hidden #chatSidebar' in styles
    assert 'body.commands-hidden #commandSidebar' in styles
    assert '#commandSidebar[hidden]' in styles
    assert '@media (max-width: 740px)' in styles
    assert '#chatSidebar { display: none; position: fixed; inset: 0; z-index: 2; width: 100%;' in styles
    assert 'id="closeChats"' in read_source('index.html')


def test_workspace_controls_have_state_and_accessible_names():
    page = read_source('index.html')
    script = read_source('workspace.js')
    for element_id in ('toggleChats', 'toggleCommands', 'layoutToggle', 'closeCommands'):
        assert f'id="{element_id}"' in page
        assert f"workspaceElement('{element_id}')" in script
    assert 'aria-pressed' in page
    assert 'aria-label="Color theme"' in page


def test_error_text_uses_a_contrasting_theme_token():
    styles = read_source('style.css')
    themes = read_source('themes.css')
    assert 'color:var(--error-text,#ffb9a3)' in styles
    for theme, color in (
        ('paper', '#8f2f20'),
        ('solarized', '#a33b2a'),
        ('telekolleg', '#7d281d'),
    ):
        section = themes.split(f':root[data-theme="{theme}"]', 1)[1]
        assert f'--error-text: {color}' in section.split('}', 1)[0]


def test_chat_overview_has_a_desktop_resizer_and_mobile_fallback():
    page = read_source('index.html')
    styles = read_source('themes.css')
    script = read_source('workspace.js')
    assert 'id="chatResize"' in page
    assert 'role="separator"' in page
    assert 'aria-orientation="vertical"' in page
    assert '#chatResize { display: none; }' in styles
    assert 'pointerdown' in script and 'pointermove' in script
    assert "event.key === 'ArrowLeft'" in script
    assert "workspaceStore.set('chatWidth'" in script
    assert 'CHAT_WIDTH_MIN = 180' in script and 'CHAT_WIDTH_MAX = 560' in script



def test_retro_and_tool_text_use_readable_theme_tokens():
    styles = read_source('style.css')
    themes = read_source('themes.css')
    assert 'button.accent,b{' not in styles
    assert '.author{color:var(--mint)' in styles
    assert '.author-brand{font-family:system-ui,sans-serif' in styles
    assert '.markdown strong,.markdown b{color:var(--text' in styles
    assert 'button.accent, .brand b, #welcome b' in themes
    assert 'content: "AXIOMANT / WORKSTATION"' in themes
    assert 'color: #7d2e2280' not in themes
    assert '.markdown strong, .markdown b, details pre, #command, #voiceCommand' in themes
