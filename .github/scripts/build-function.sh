#!/usr/bin/env bash
# GitHub-hosted Ubuntu runner. This step has no cloud credentials.
set -euo pipefail
target=$1
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
case "$target" in
  api-testing)
    url=https://github.com/official-stockfish/Stockfish/releases/download/sf_19/stockfish-linux-x86-64-universal.tar.gz
    sha=9defc0d4e55d49c65a6d042f3e571a39fcea499ade6dbe741b53b8c65e03611f
    ;;
  testing|production|production-ydb)
    url=https://mirror.yandex.ru/ubuntu/pool/universe/s/stockfish/stockfish_14.1-1_amd64.deb
    sha=d232c613e94320740ee9e046a252a583a498818d7431a47ec65712258786adef
    ;;
  *) exit 2 ;;
esac
curl --fail --silent --show-error --location --retry 3 "$url" -o "$work/engine"
echo "$sha  $work/engine" | sha256sum --check
if [[ "$target" != api-testing ]]; then
  dpkg-deb -x "$work/engine" "$work/deb"
  cp "$work/deb/usr/games/stockfish" "$work/stockfish"
  cp "$work/deb/usr/share/doc/stockfish/copyright" "$work/copyright"
  engine="$work/stockfish"
  entrypoint=shared_alice_serverless
  if [[ "$target" == production ]]; then entrypoint=alice_serverless; fi
else
  tar -xzf "$work/engine" -C "$work" stockfish/stockfish-linux-x86-64-universal stockfish/Copying.txt
  engine="$work/stockfish/stockfish-linux-x86-64-universal"
  entrypoint=app_serverless
fi
extra=()
if [[ "$target" == testing ]]; then
  python -m pip install -q --no-compile --target "$work/deps" -r requirements-app.txt
  extra=(--testing-deps "$work/deps")
fi
PYTHONHASHSEED=0 python scripts/build_app_bundle.py --target "$target" --stockfish "$engine" --output dist/function.zip "${extra[@]}"
(cd dist && sha256sum function.zip > function.sha256)
# Test imports and a real UCI move with only the files/dependencies shipped to this function.
unzip -q dist/function.zip -d "$work/app"
python -m venv "$work/venv"
cd "$work/app"
if [[ "$target" == testing ]]; then
  # Use the same entry point as the pilot, without pip, external packages or a writable cache.
  SHARED_GAMES_ENABLED=true CHESS_STORAGE=ydb SHARED_ALICE_AUTH=dialogs_iam "$work/venv/bin/python" -B - <<'PY'
import os
import sys
import zipimport
from pathlib import Path

root = Path.cwd()
archive = root / 'ydb-sdk.zip'
assert archive.is_file() and not (root / 'ydb').exists()
assert not list(root.rglob('*.pyc'))

compiled = []
def verify_cache(event, args):
    if event == 'compile' and isinstance(args[1], str) and args[1].startswith(str(archive) + os.sep):
        compiled.append(args[1])

sys.addaudithook(verify_cache)
import shared_alice_serverless
import ydb, chess, pydantic
from shared_chess import dialog

assert isinstance(ydb.__loader__, zipimport.zipimporter)
assert not compiled, compiled
for name, module in sys.modules.copy().items():
    if name == 'ydb' or name.startswith('ydb.'):
        assert Path(module.__file__).is_relative_to(archive) and module.__file__.endswith('.pyc'), name
for module in (chess, pydantic, shared_alice_serverless, dialog):
    assert Path(module.__file__).is_relative_to(root)
PY
else
  "$work/venv/bin/python" -m pip install -q -r requirements.txt
fi
timeout 60s "$work/venv/bin/python" - "$entrypoint" "$target" <<'PY'
import importlib
import sys
from pathlib import Path

from game import Game

assert callable(importlib.import_module(sys.argv[1]).handler)
if sys.argv[2] in ('testing', 'production-ydb'):
    import chess
    from shared_chess.openings import book_move

    for level in range(1, 21):
        board = chess.Board()
        assert book_move(board, level) in board.legal_moves
        board.push_san('e4')
        assert book_move(board, level) in board.legal_moves
else:
    assert not Path('shared_chess/books').exists()
with Game() as game:
    assert game.comp_move()
    name = game.engine.id['name']
    expected = 'Stockfish 19' if sys.argv[1] == 'app_serverless' else 'Stockfish 14.1'
    assert name == expected, (name, expected)
    print('Verified UCI engine:', name)
if sys.argv[1] != 'alice_serverless':
    import chess
    from shared_chess.deadline import budget
    from shared_chess.service import stockfish_move

    for level in (1, 20):
        with budget(2.5):
            board = chess.Board()
            assert stockfish_move(board, level) in board.legal_moves
if sys.argv[2] in ('testing', 'production-ydb'):
    from shared_chess.openings import opening_or_stockfish, pilot_stockfish

    board = chess.Board()
    assert opening_or_stockfish(board, 1) in board.legal_moves
    assert pilot_stockfish._engine is None
    board.fullmove_number = 16  # Вне книги.
    with budget(2.5), pilot_stockfish.prepare(lambda: True):
        assert pilot_stockfish._starting is not None
        board.push(opening_or_stockfish(board, 1))
    engine = pilot_stockfish._engine
    with budget(2.5):
        assert opening_or_stockfish(board, 20) in board.legal_moves
    assert pilot_stockfish._engine is engine and not engine.returncode.done()
    # При штатном выходе Python должен остановить UCI через atexit без зависания.
PY
