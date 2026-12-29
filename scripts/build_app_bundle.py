#!/usr/bin/env python3
"""Build Cloud Functions ZIPs from an explicit list of runtime modules."""

import argparse
import hashlib
import io
import py_compile
import re
import struct
import sys
import tempfile
import zipfile
from pathlib import Path

COMMON = (
    'game.py',
    'game_state.py',
    'skill_state.py',
    'move_extractor.py',
    'metrics.py',
    'position_query.py',
    'speaker.py',
)
SKILL = (
    'alice_serverless.py',
    'alice_chess.py',
    'alice_state.py',
    'logging_config.py',
    'text_preparer.py',
    'texts.py',
    'tts_builder.py',
)


def build(engine, destination, include_skill=False, *, target=None, testing_deps=None):
    if testing_deps is not None and (
        target != 'testing' or sys.implementation.cache_tag != 'cpython-314' or sys.flags.optimize
    ):
        raise ValueError('Precompiled dependencies require testing and CPython 3.14 without optimization')
    if target is None:
        target = 'testing' if include_skill else 'api-testing'
    if target not in ('testing', 'production', 'production-ydb', 'api-testing'):
        raise ValueError('Unknown function target')
    root = Path(__file__).resolve().parents[1]
    raw = engine.read_bytes()
    if raw[:6] != b'\x7fELF\x02\x01' or struct.unpack('<H', raw[18:20])[0] != 62:
        raise ValueError('Нужен ELF64 Linux x86-64')
    versions = [tuple(map(int, m.split(b'.'))) for m in re.findall(rb'GLIBC_([0-9]+\.[0-9]+)', raw)]
    if versions and max(versions) > (2, 35):
        raise ValueError('Бинарник требует GLIBC новее 2.35')
    files = [root / name for name in COMMON]
    if target != 'production':
        if target != 'production-ydb':
            files.append(root / 'app_serverless.py')
        files.extend((root / 'shared_chess').glob('*.py'))
    # Общий сервис использует штатный диалог и при авторизованном вызове /v1/skill.
    files.extend(root / name for name in SKILL)
    for directory in ('handlers', 'request_validators'):
        files.extend((root / directory).glob('*.py'))
    if target == 'testing':
        files.append(root / 'scripts' / 'engine_probe.py')
    if target in ('testing', 'production-ydb'):
        files.append(root / 'shared_alice_serverless.py')
        books = root / 'shared_chess' / 'books'
        files.extend(books / f'{rating}.bin' for rating in (900, 1100, 1400, 1600, 1900, 2100))
        files.append(books / 'SOURCE.txt')
    requirements = 'requirements.txt' if target == 'production' else 'requirements-app.txt'
    if target != 'api-testing':
        license_file = engine.parent / 'copyright'
        source = 'Stockfish 14.1-1 (Ubuntu). https://launchpad.net/ubuntu/+source/stockfish/14.1-1\n'
    else:
        license_file = engine.parent / 'Copying.txt'
        if not license_file.exists():
            license_file = engine.parent / 'COPYING'
        source = 'Stockfish 19. https://github.com/official-stockfish/Stockfish/tree/sf_19\n'

    def write(archive, name, data, mode=0o100644, *, compression=zipfile.ZIP_DEFLATED):
        # Fixed timestamps, modes and order make the digest independent of checkout time.
        info = zipfile.ZipInfo(name)
        info.create_system = 3
        info.external_attr = mode << 16
        archive.writestr(info, data, compress_type=compression)

    destination.parent.mkdir(parents=True, exist_ok=True)
    members = {path.relative_to(root).as_posix(): path for path in sorted(files)}
    sdk = {}
    if testing_deps is not None:
        for path in sorted(testing_deps.rglob('*')):
            relative = path.relative_to(testing_deps)
            if relative.parts[0] == 'bin' or '__pycache__' in relative.parts or not path.is_file():
                continue
            name = relative.as_posix()
            if name in members or name in ('requirements.txt', 'stockfish', 'ydb-sdk.zip'):
                raise ValueError(f'Package collision: {name}')
            if relative.parts[0] == 'ydb':
                if path.suffix in ('.so', '.pyd', '.dylib'):
                    raise ValueError(f'Native module cannot be loaded from ZIP: {name}')
                sdk[name] = path
                members['probe-control/' + name] = path
            else:
                members[name] = path
        if 'ydb/__init__.py' not in sdk:
            raise ValueError('Missing YDB SDK')
    with tempfile.TemporaryDirectory() as tmp, zipfile.ZipFile(destination, 'w') as bundle:
        for name, path in members.items():
            write(bundle, name, path.read_bytes())
        if testing_deps is None:
            write(bundle, 'requirements.txt', (root / requirements).read_bytes())
        else:
            # zipimport читает соседние .pyc, а не __pycache__. Сжимаем только внешний ZIP.
            buffer = io.BytesIO()
            with zipfile.ZipFile(buffer, 'w') as archive:
                for name, path in sdk.items():
                    write(archive, name, path.read_bytes(), compression=zipfile.ZIP_STORED)
                    if name.endswith('.py'):
                        output = Path(tmp) / 'module.pyc'
                        py_compile.compile(
                            path,
                            cfile=str(output),
                            dfile=name,
                            doraise=True,
                            invalidation_mode=py_compile.PycInvalidationMode.CHECKED_HASH,
                        )
                        write(archive, name + 'c', output.read_bytes(), compression=zipfile.ZIP_STORED)
            write(bundle, 'ydb-sdk.zip', buffer.getvalue())
        write(bundle, 'stockfish', raw, 0o100755)
        write(bundle, 'STOCKFISH_COPYING.txt', license_file.read_bytes())
        write(bundle, 'STOCKFISH_SOURCE.txt', source.encode())
    return hashlib.sha256(destination.read_bytes()).hexdigest()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--stockfish', required=True, type=Path)
    parser.add_argument('--output', type=Path, default=Path('prototype-data/cloud/app-testing.zip'))
    parser.add_argument('--testing-deps', type=Path)
    group = parser.add_mutually_exclusive_group()
    group.add_argument(
        '--target', choices=('testing', 'production', 'production-ydb', 'api-testing'), default='api-testing'
    )
    group.add_argument(
        '--include-skill', dest='target', action='store_const', const='testing', help='Alias for --target testing'
    )
    args = parser.parse_args()
    print(build(args.stockfish, args.output, target=args.target, testing_deps=args.testing_deps))
