"""Временный профиль загрузки SDK на CPython 3.14, только в тестовом ZIP."""

import importlib.util
import os
import sys
import time
from importlib import _bootstrap, _bootstrap_external, import_module

GROUPS = {
    'grpc': ('grpc',),
    'protobuf': ('google.protobuf', 'google._upb', 'ydb._grpc.v', 'ydb._grpc.common'),
    'topic': ('ydb.topic', 'ydb._topic', 'ydb._grpc.grpcwrapper.ydb_topic'),
    'async': ('ydb.aio', 'ydb.coordination', 'aiohttp'),
    'extra': ('ydb.export', 'ydb.scripting', 'ydb.draft', 'ydb.import_client'),
    'query': ('ydb.query', 'ydb._grpc.grpcwrapper.ydb_query'),
    'sdk': ('ydb',),
    'stdlib': ('dataclasses', 'inspect', 'xml', 'importlib', 'email', 'http', 'ssl', 'urllib', 'multiprocessing'),
    'asyncio': ('asyncio', '_asyncio'),
}


def measure():
    mon = sys.monitoring
    tool = next((i for i in range(5, -1, -1) if mon.get_tool(i) is None), None)
    if tool is None:
        import_module('ydb')
        return None
    find = _bootstrap._find_and_load_unlocked.__code__
    pyc = _bootstrap_external._compile_bytecode.__code__
    source = _bootstrap_external.SourceFileLoader.source_to_code.__code__
    read = _bootstrap_external.SourceFileLoader.get_data.__code__
    stats = {'pyc': 0, 'src': 0, 'read_ms': 0.0, 'compile_ms': 0.0}
    samples = []
    stack = []
    clock = time.perf_counter

    def begin(code, offset):
        name = sys._getframe(1).f_locals['name'] if code is find else ''
        if code is pyc or code is source:
            module = stack[-1][1] if stack else ''
            if module.startswith('ydb'):
                key = 'ydb_pyc' if code is pyc else 'ydb_source'
                stats[key] = stats.get(key, 0) + 1
        stack.append([code, name, clock(), 0.0])

    def unwind(code, offset, error):
        if code is read or code in validators:
            key = code.co_name + '_' + type(error).__name__
            stats[key] = stats.get(key, 0) + 1
        end(code, offset, error)

    validators = (
        _bootstrap_external._classify_pyc.__code__,
        _bootstrap_external._validate_hash_pyc.__code__,
        _bootstrap_external._validate_timestamp_pyc.__code__,
    )

    def end(code, offset, result):
        if not stack or stack[-1][0] is not code:
            return
        _, name, started, nested = stack.pop()
        elapsed = (clock() - started) * 1000
        if code is find:
            if stack:
                stack[-1][3] += elapsed
            samples.append((name, elapsed - nested))
        elif code is read:
            stats['read_ms'] += elapsed
        elif code is pyc:
            stats['pyc'] += 1
            stats['decode_ms'] = stats.get('decode_ms', 0) + elapsed
        else:
            stats['src'] += 1
            stats['compile_ms'] += elapsed

    mon.use_tool_id(tool, 'sdk import')
    try:
        mon.register_callback(tool, mon.events.PY_START, begin)
        mon.register_callback(tool, mon.events.PY_RETURN, end)
        mon.register_callback(tool, mon.events.PY_UNWIND, unwind)
        for obj in (find, pyc, source, read):
            mon.set_local_events(tool, obj, mon.events.PY_START | mon.events.PY_RETURN)
        mon.set_events(tool, mon.events.PY_UNWIND)
        start = clock()
        sdk = import_module('ydb')
        stats['total'] = (clock() - start) * 1000
    finally:
        mon.clear_tool_id(tool)
        mon.free_tool_id(tool)
    for name, elapsed in samples:
        key = next((k for k, prefixes in GROUPS.items() if name.startswith(prefixes)), 'other')
        stats[key] = stats.get(key, 0) + elapsed
    stats['count'] = len(samples)
    stats['aiohttp_loaded'] = int('aiohttp' in sys.modules)
    stats['balanced'] = int(not stack)
    stats['optimize'] = sys.flags.optimize
    stats['prefix'] = int(sys.pycache_prefix is not None)
    stats['cache'] = int(os.path.isfile(sdk.__cached__))
    sibling = os.path.join(os.path.dirname(sdk.__file__), '__pycache__', '__init__.cpython-314.pyc')
    stats['sibling'] = int(os.path.isfile(sibling))
    profile = {k: round(v, 2) for k, v in stats.items()}
    profile['top'] = [(k, round(v, 2)) for k, v in sorted(samples, key=lambda x: -x[1])[:6]]
    profile['runtime'] = sys.version.split()[0]
    profile['loader'] = type(sdk.__loader__).__name__
    profile['magic'] = importlib.util.MAGIC_NUMBER.hex()
    try:
        with open(sdk.__cached__, 'rb') as cache:
            header = cache.read(16)
        with open(sdk.__file__, 'rb') as module:
            data = module.read()
        profile['cache_magic'] = header[:4].hex()
        profile['flags'] = int.from_bytes(header[4:8], 'little')
        profile['hash_match'] = header[8:16] == importlib.util.source_hash(data)
    except OSError as error:
        profile['read_error'] = type(error).__name__
    return profile
