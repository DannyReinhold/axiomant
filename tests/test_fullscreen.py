from concurrent.futures import ThreadPoolExecutor
from queue import Queue
from time import monotonic, sleep
from types import SimpleNamespace

from prompt_toolkit import PromptSession
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput
from rich.panel import Panel

from axiomant.cli import build_parser
from axiomant.config import AppConfig, load_config
from axiomant.fullscreen import Screen, ScreenRenderer, Transcript, Viewport
from axiomant.ui import print_chat_transcript


def visible(view, height=20):
    content = view.create_content(36, height)
    return '\n'.join(''.join(text for _, text in content.get_line(i))
                     for i in range(content.line_count))


def test_default_and_classic(tmp_path):
    path = tmp_path / 'config.toml'
    args = SimpleNamespace(config=path)
    assert not AppConfig().ui.fullscreen
    assert not load_config(args).ui.fullscreen
    path.write_text('[ui]\nfullscreen = true\n')
    assert load_config(args).ui.fullscreen
    path.write_text('[ui]\nfullscreen = false\n')
    assert not load_config(args).ui.fullscreen
    for argv in [['--classic'], ['chat', '--classic'], ['--classic', 'chat']]:
        assert build_parser().parse_args(argv).classic


def test_renderer_and_viewport():
    log = Transcript()
    view = Viewport(log)
    renderer = ScreenRenderer(log, AppConfig(), live=False)
    renderer.start()
    renderer.thinking('details')
    renderer.checkpoint()
    renderer.tool_start('test')
    renderer.tool_done(Panel('output'))
    renderer.checkpoint()
    renderer.tool_done(Panel('failure'), ok=False)
    renderer.content('answer')
    renderer.flush()
    text = visible(view)
    assert 'details' not in text and 'output' not in text
    assert 'failure' in text and 'answer' in text
    view.move(-1)
    view.move(-1)
    view.toggle()
    assert 'output' in visible(view)
    view.move(-1)
    view.toggle()
    assert 'details' in visible(view)
    view.follow()
    assert 'answer' in visible(view, 3)
    view.page(-1)
    log.print('new')
    assert 'new' not in visible(view, 3)
    view.follow()
    assert 'new' in visible(view, 3)
    log.clear()
    assert not visible(view)


def test_saved_sections():
    cfg = AppConfig()
    cfg.ui.show_thinking = False
    log = Transcript()
    chat = SimpleNamespace(title='test', messages=[
        {'role': 'assistant', 'thinking': 'hidden', 'tool_calls': [
            {'function': {'name': 'demo', 'arguments': 'args'}}]},
        {'role': 'tool', 'tool_ok': True, 'content': 'result-body'}])
    print_chat_transcript(log, chat, cfg)
    view = Viewport(log)
    assert 'result-body' not in visible(view)
    assert len(view.starts) == 2
    view.toggle()
    assert 'result-body' in visible(view) and 'hidden' not in visible(view)


def wait_for(predicate):
    deadline = monotonic() + 3
    while not predicate():
        assert monotonic() < deadline
        sleep(.01)


def test_pinned_editor_during_approval():
    with create_pipe_input() as pipe, ThreadPoolExecutor(1) as executor:
        owner = SimpleNamespace(cfg=AppConfig(), chat=None, _last_stats={}, _reminder_queue=Queue(),
                                session=PromptSession(input=pipe, output=DummyOutput()))
        screen = Screen(owner)
        screen.start()
        try:
            screen.console.section('test', 'output', True)
            wait_for(lambda: screen.view.starts)
            pipe.send_text('\x1b[19~draft')  # F8 while busy
            wait_for(lambda: screen.editor.text == 'draft')
            assert not screen.console.blocks[0].folded
            answer = executor.submit(screen.ask, 'approve?')
            wait_for(lambda: screen.question)
            pipe.send_text('n\r')
            assert answer.result(timeout=3) == 'n'
            assert screen.editor.text == 'draft'
            line = executor.submit(screen.read)
            wait_for(lambda: screen.idle)
            pipe.send_text('\r')
            assert line.result(timeout=3) == 'draft'
        finally:
            screen.stop()
        assert not screen.error
