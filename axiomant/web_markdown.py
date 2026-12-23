"""Convert Markdown to a small DOM instruction list, never raw HTML."""
from markdown_it import MarkdownIt


_parser = MarkdownIt('commonmark', {'html': False}).enable(['table', 'strikethrough'])


def markdown_nodes(text):
    def tokens(stream):
        for t in stream:
            if t.type == 'inline':
                yield from tokens(t.children)
            elif t.hidden:
                continue
            elif t.nesting == -1:
                yield ['/']
            elif t.nesting == 1:
                yield [t.tag, t.attrGet('href') or t.attrGet('start')]
            elif t.type in ('code_block', 'fence'):
                yield ['pre', t.content]
            elif t.type == 'code_inline':
                yield ['code', t.content]
            elif t.type in ('hardbreak', 'hr'):
                yield [t.tag]
            elif t.type == 'softbreak':
                yield ['text', '\n']
            else:
                # Remote images must never trigger an automatic request.
                yield ['text', t.content]
    return list(tokens(_parser.parse(text)))
