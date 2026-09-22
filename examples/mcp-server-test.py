import json, sys

def send(obj):
    sys.stdout.write(json.dumps(obj) + '\n')
    sys.stdout.flush()

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    try:
        msg = json.loads(line)
    except Exception:
        continue
    m = msg.get('method')
    if m == 'initialize':
        send({'jsonrpc': '2.0', 'id': msg['id'], 'result': {
            'protocolVersion': '2024-11-05',
            'capabilities': {'tools': {}},
            'serverInfo': {'name': 'test-mcp-server', 'version': '0.1.0'},
        }})
    elif m == 'tools/list':
        send({'jsonrpc': '2.0', 'id': msg['id'], 'result': {'tools': [
            {'name': 'echo', 'description': 'echo back the input',
             'inputSchema': {'type': 'object', 'properties': {'text': {'type': 'string'}}}},
            {'name': 'add', 'description': 'add two numbers',
             'inputSchema': {'type': 'object', 'properties': {'a': {'type': 'number'}, 'b': {'type': 'number'}}}},
        ]}})
    elif m == 'tools/call':
        name = msg.get('params', {}).get('name')
        args = msg.get('params', {}).get('arguments', {})
        if name == 'echo':
            out = args.get('text', '')
        elif name == 'add':
            out = str(args.get('a', 0) + args.get('b', 0))
        else:
            out = 'unknown tool'
        send({'jsonrpc': '2.0', 'id': msg['id'], 'result': {'content': [{'type': 'text', 'text': out}]}})
    elif m == 'ping':
        send({'jsonrpc': '2.0', 'id': msg.get('id'), 'result': {}})
