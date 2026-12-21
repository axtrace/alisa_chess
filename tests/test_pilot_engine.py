import sys
import textwrap
from concurrent.futures import Future
from unittest.mock import Mock

import chess
import chess.engine
import pytest

from shared_chess import pilot_engine
from shared_chess.deadline import budget
from shared_chess.pilot_engine import PilotEngine


@pytest.fixture
def uci(tmp_path, monkeypatch):
    # Реальный дочерний процесс с управляемыми отказами, без бинарника Stockfish.
    script = tmp_path / 'uci.py'
    commands = tmp_path / 'commands'
    script.write_text(
        textwrap.dedent("""\
        import sys
        import time

        with open(sys.argv[1], 'a', buffering=1) as log:
            for line in sys.stdin:
                cmd = line.strip()
                print(cmd, file=log)
                if cmd == 'uci':
                    print('option name Skill Level type spin default 0 min 0 max 20')
                    print('uciok', flush=True)
                elif cmd == 'isready' and sys.argv[2] != 'no-ping':
                    print('readyok', flush=True)
                    if sys.argv[2] == 'stale':
                        sys.argv[2] = 'no-ping'
                elif cmd.startswith('position'):
                    move = 'e7e5' if cmd.endswith('moves e2e4') else 'e2e4'
                elif cmd.startswith('go'):
                    if sys.argv[2] == 'hang':
                        time.sleep(20)
                    print('bestmove ' + move, flush=True)
                elif cmd == 'quit':
                    if sys.argv[2] == 'ignore-quit':
                        time.sleep(20)
                    break
        """),
        encoding='utf-8',
    )
    engines = []
    failures = []

    def launch(command, **kwargs):
        if engines:
            assert engines[-1].returncode.done(), 'Два живых процесса одновременно'
        mode = failures.pop(0) if failures else 'ok'
        args = [sys.executable, str(script), str(commands), mode]
        engine = chess.engine.SimpleEngine.popen(chess.engine.UciProtocol, args, **kwargs)
        engines.append(engine)
        return engine

    monkeypatch.setattr(chess.engine.SimpleEngine, 'popen_uci', launch)
    pilot = PilotEngine()
    try:
        yield pilot, engines, failures, commands
    finally:
        pilot.close()
        for engine in engines:
            assert engine.returncode.done()


def test_reuse_resets_game_skill_and_position(uci):
    pilot, engines, _, commands = uci
    board = chess.Board()
    first = pilot(board, 1)
    assert first.uci() == 'e2e4'
    board.push(first)
    assert pilot(board, 18).uci() == 'e7e5'
    assert pilot(chess.Board(), 1) == first
    assert len(engines) == 1
    assert not engines[0].returncode.done()
    pilot.close()
    pilot.close()
    lines = commands.read_text().splitlines()
    assert lines.count('quit') == 1
    assert lines.count('ucinewgame') == 3
    assert [s for s in lines if s.startswith('position')] == [
        'position startpos',
        'position startpos moves e2e4',
        'position startpos',
    ]
    assert [s.split()[-1] for s in lines if 'Skill Level' in s] == ['1', '18', '1']


@pytest.mark.parametrize('mode', ['stale', 'dead'])
def test_unhealthy_engine_replaced_before_search(uci, mode):
    pilot, engines, failures, commands = uci
    failures.append(mode)
    board = chess.Board()
    pilot(board, 1)
    if mode == 'dead':
        engines[0].close()
        engines[0].returncode.result(timeout=1)
    with budget(2.5):
        assert pilot(board, 1) in board.legal_moves
    assert len(engines) == 2
    assert commands.read_text().count('go movetime') == 2


def test_search_timeout_does_not_repeat_move(uci):
    pilot, engines, failures, commands = uci
    failures.append('hang')
    board = chess.Board()
    with budget(2.5), pytest.raises(TimeoutError):
        pilot(board, 1)
    engines[0].returncode.result(timeout=1)
    assert not board.move_stack and commands.read_text().count('go movetime') == 1
    assert pilot(board, 1) in board.legal_moves
    assert len(engines) == 2


def test_force_stop_when_quit_is_ignored(uci):
    pilot, engines, failures, _ = uci
    failures.append('ignore-quit')
    pilot(chess.Board(), 1)
    pilot.close()
    assert engines[0].returncode.result(timeout=1) != 0


def test_late_start_closed_before_replacement(monkeypatch):
    pilot = PilotEngine()
    ready = Future()
    launch = Mock(return_value=ready)
    monkeypatch.setattr(pilot_engine, '_launch', launch)
    with budget(0.6), pytest.raises(TimeoutError):
        pilot(chess.Board(), 1)
    with pytest.raises(TimeoutError):
        pilot(chess.Board(), 1)
    launch.assert_called_once()
    engine = Mock(returncode=Future())
    ready.set_result(engine)
    engine.close.assert_called_once()
    engine.returncode.set_result(-9)
    pilot.close()


def test_no_start_when_commit_reserve_is_at_risk(_stub_stockfish_engine):
    with budget(0.4), pytest.raises(TimeoutError):
        PilotEngine()(chess.Board(), 1)
    _stub_stockfish_engine.assert_not_called()
