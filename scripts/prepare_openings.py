"""Воспроизводимая выборка из CC0-книг Rapid, books-2020-05-v1. См. docs/openings.md."""

import argparse
import hashlib
from pathlib import Path

import chess
import chess.polyglot as polyglot

DIGESTS = {
    900: 'e3310b446a35a5d74be485c1a0af91611bfaeafbb8035dfdd079d51d0adb2101',
    1100: 'c41bda4db416ec2739f4f9e622c6c14c48bc434032a31074e4b57a57d5312093',
    1400: '44b3bf6e6b1fb6238f818607c1f80091a0f751a9e40e7cbede1030ea53f854d2',
    1600: '7a009a2271fe93b53b894cab0a73c74657e5b8544d95fa24ceeb77187201c8b3',
    1900: 'a5b89d9ae9b9377f3b990e4408927a5a3162551c1e6fc8c8783af65d7f9ae7e7',
    2100: '73fff2726d6e6618552253a6fcd2b1fac8c40c23641e082b099bf7b51d4108a6',
}


def allows_mate(board):
    for reply in board.legal_moves:
        if board.gives_check(reply):
            board.push(reply)
            mate = board.is_checkmate()
            board.pop()
            if mate:
                return True
    return False


def compact(reader, moves):
    positions = {}
    shortest = {}
    board = chess.Board()

    def visit():
        key = polyglot.zobrist_hash(board)
        # При перестановке ходов более короткий путь оставляет больше глубины для обхода.
        if shortest.get(key, 2 * moves) <= board.ply():
            return
        shortest[key] = board.ply()
        entries = sorted(reader.find_all(board), key=lambda e: (-e.weight, e.raw_move))
        total = sum(e.weight for e in entries)
        for index, entry in enumerate(entries):
            board.push(entry.move)
            if index < 3 and entry.weight * 10 >= total and not allows_mate(board):
                positions[key, entry.raw_move] = entry.weight
            # Игрок может выбрать и редкое продолжение.
            if board.ply() < 2 * moves:
                visit()
            board.pop()

    visit()
    return b''.join(polyglot.ENTRY_STRUCT.pack(k, move, w, 0) for (k, move), w in sorted(positions.items()))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source', type=Path)
    parser.add_argument('--moves', type=int, choices=range(1, 16), default=15, help='Число ходов каждой стороны')
    parser.add_argument('--output', type=Path, default=Path(__file__).resolve().parents[1] / 'shared_chess' / 'books')
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    for rating, digest in DIGESTS.items():
        path = args.source / f'lichess_{rating}_rapid_2020-05.bin'
        if hashlib.sha256(path.read_bytes()).hexdigest() != digest:
            raise ValueError(f'Не совпала контрольная сумма {path.name}')
        with polyglot.open_reader(path) as reader:
            data = compact(reader, args.moves)
        (args.output / f'{rating}.bin').write_bytes(data)
        print(rating, len(data) // polyglot.ENTRY_STRUCT.size, 'ходов,', len(data), 'байт', flush=True)


if __name__ == '__main__':
    main()
