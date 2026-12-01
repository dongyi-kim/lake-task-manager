"""Read only routing strings from spooled JSON, without materializing arguments.

This is an admission hint, never JSON validation or authorization. The SDK still
validates the complete request. Memory is bounded by one 64KiB chunk and two
object frames, even for a large string or deeply nested argument.
"""
import json
import re

_TOKEN = re.compile(br'[{}\[\],:"]')
_STRING = re.compile(br'["\\]')


def _tokens(stream):
    chunk, pos = b'', 0
    while True:
        if pos == len(chunk):
            chunk, pos = stream.read(64 * 1024), 0
            if not chunk:
                return
        match = _TOKEN.search(chunk, pos)
        if match is None:
            pos = len(chunk)
            continue
        char, pos = match.group(), match.end()
        if char != b'"':
            yield char, None
            continue
        raw = bytearray(b'"')
        oversized = False
        while True:
            match = _STRING.search(chunk, pos)
            end = match.end() if match else len(chunk)
            room = max(0, 512 - len(raw))
            raw.extend(chunk[pos:min(end, pos + room)])
            oversized |= end - pos > room
            pos = end
            if match and match.group() == b'"':
                try:
                    value = None if oversized else json.loads(raw)
                except ValueError:
                    value = None
                yield b'string', value
                break
            if match:  # Skip one escaped byte, including a quote or backslash.
                if pos == len(chunk):
                    chunk, pos = stream.read(64 * 1024), 0
                    if not chunk:
                        return
                if len(raw) < 512:
                    raw.extend(chunk[pos:pos + 1])
                else:
                    oversized = True
                pos += 1
            if pos == len(chunk):
                chunk, pos = stream.read(64 * 1024), 0
                if not chunk:
                    return


def routing_fields(stream):
    method = tool = None
    depth, frames = 0, {}
    for token, value in _tokens(stream):
        if token in (b'{', b'['):
            parent = frames.get(depth)
            context = 'root' if depth == 0 else (
                'params' if depth == 1 and parent and parent['key'] == 'params' else None)
            depth += 1
            if depth <= 2:
                frames[depth] = dict(context=context if token == b'{' else None, key=None, expecting=True)
        elif token in (b'}', b']'):
            frames.pop(depth, None)
            depth = max(0, depth - 1)
        elif depth <= 2 and depth in frames:
            frame = frames[depth]
            if token == b',':
                frame['expecting'] = True
            elif token == b'string':
                if frame['expecting']:
                    frame.update(key=value, expecting=False)
                    if frame['context'] == 'root' and value == 'params': tool = None
                    if frame['context'] == 'root' and value == 'method': method = None
                    if frame['context'] == 'params' and value == 'name': tool = None
                elif frame['context'] == 'root' and frame['key'] == 'method':
                    method = value
                elif frame['context'] == 'params' and frame['key'] == 'name':
                    tool = value
    return method, tool
