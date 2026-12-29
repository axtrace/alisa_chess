import logging
import re

import chess

logger = logging.getLogger(__name__)


class MoveExtractor:
    """
    Class for extract move from user speech
    """

    file_map = {
        # allowed low register only
        # анна, борис и прочее - из официального фонетического алфавита
        'a': {'a', 'а', 'эй', 'ai', 'alpha', 'анна'},
        'b': {'b', 'bee', 'be', 'б', 'бэ', 'би', 'bravo', 'борис'},
        'c': {'c', 'cee', 'see', 'sea', 'ц', 'цэ', 'си', 'с', 'charlie', 'цапля'},
        'd': {'d', 'dee', 'di', 'de', 'д', 'дэ', 'ди', 'де', 'до', 'да', 'дай', 'delta', 'дмитрий'},
        'e': {'e', 'е', 'ee', 'и', 'echo', 'елена'},
        'f': {'f', 'ef', 'фе', 'фи', 'фэ', 'ф', 'эф', 'foxtrot', 'федор'},
        'g': {'g', 'gee', 'je', 'г', 'гэ', 'ге', 'ж', 'жи', 'же', 'жэ', 'джи', 'golf', 'женя'},
        'h': {'h', 'aitch', 'аш', 'ш', 'эйч', 'x', 'xa', 'xe', 'xэ', 'hotel', 'шура'},
    }

    ranks = dict(zip('один два три четыре пять шесть семь восемь'.split(), '12345678', strict=True))

    piece_map = {
        # allowed low register only
        'K': {'king', 'король', 'кинг'},
        'Q': {'queen', 'ферзь', 'королева', 'квин', 'ферз'},
        'R': {'rook', 'ладья', 'ура', 'тура', 'лада'},
        'N': {'knight', 'конь', 'лошадь', 'кон'},
        'B': {'bishop', 'слон', 'офицер', 'сон', 'салон', 'fou', 'loper'},
        'p': {'pawn', 'пешка'},
    }

    castling_map = {
        'O-O': {
            'короткая рокировка',
            'два нуля',
            'два ноля',
            'ноль ноль',
            '00',
            'kingside castling',
            'castling short',
            'short castling',
            '0-0',
            'O-O',
            'О-О',
        },
        'O-O-O': {
            'длинная рокировка',
            'три нуля',
            'три ноля',
            'ноль ноль ноль',
            '000',
            'queenside castling',
            'castling long',
            'long castling',
            '0-0-0',
            'O-O-O',
            'О-О-О',
            'трио',
        },
    }

    def __init__(self):
        pass

    def _get_intents_(self, req):
        """Получает интенты из запроса."""
        if 'request' in req and 'nlu' in req['request'] and 'intents' in req['request']['nlu']:
            return req['request']['nlu']['intents']
        return None

    def _color_by_intents_(self, req):
        """Extract color from intents."""
        intents = self._get_intents_(req)
        if intents:
            if 'WHITE_WORD' in intents:
                return True, 'WHITE'
            elif 'BLACK_WORD' in intents:
                return True, 'BLACK'
        return False, ''

    def extract_color(self, request):
        """Extract color from request."""
        # try to get color from intents
        intent_color = self._color_by_intents_(request)
        if intent_color[0]:
            return intent_color

        # try to get color from tokens
        if 'request' in request and 'command' in request['request']:
            command = request['request']['command'].lower()
            if any(word in command for word in ['белый', 'белые', 'white']):
                return True, 'WHITE'
            elif any(word in command for word in ['черный', 'черные', 'black']):
                return True, 'BLACK'

        return False, ''

    def extract_move(self, request, board):
        """Извлекает ход из запроса пользователя."""
        # Проверяем рокировку
        logger.debug(f'Extracting move from request: {request}')
        castling_move, castling_type = self._extract_castling_move(request)
        if castling_move:
            logger.info(f'Castling move found: {castling_type}')
            return [castling_type], castling_type

        # Пробуем извлечь ход из интентов
        extracted_move_structure = self._extract_move_from_intents(request)
        logger.debug(f'Extracted move from intents: {extracted_move_structure}')

        if not (extracted_move_structure.get('file_from') and extracted_move_structure.get('rank_from')):
            # Неполный интент не должен терять явно произнесённую исходную клетку.
            parsed = self._extract_move_from_text(request)
            if parsed.get('file_from') and parsed.get('rank_from'):
                for key in ('piece', 'promotion_piece'):
                    parsed[key] = parsed[key] or extracted_move_structure.get(key, '')
                extracted_move_structure = parsed
            elif not extracted_move_structure:
                extracted_move_structure = parsed
            logger.debug(f'Extracted move from text: {extracted_move_structure}')

        if not extracted_move_structure:
            logger.info(f'No move found in request command: {request.get("request", {}).get("command", "")}')
            return None, None
        extracted_move = extracted_move_structure.get('move', '')
        matching_moves = self._find_matching_moves(board, extracted_move_structure)
        logger.info(f'Matching moves: {matching_moves}')
        return matching_moves, extracted_move

    def _extract_move_from_intents(self, request):
        """Извлекает ход из интентов."""
        intents = self._get_intents_(request)
        move_structure = {}
        if not intents:
            return move_structure

        # Проверяем интент CHESS_MOVE
        if 'CHESS_MOVE' in intents:
            slots = intents['CHESS_MOVE']['slots']
            piece = self._get_piece_from_intent(slots.get('piece', {}).get('value', ''))
            file_from = slots.get('file_from', {}).get('value', '')
            rank_from = slots.get('rank_from', {}).get('value', '')
            file_to = slots.get('file_to', {}).get('value', '')
            rank_to = slots.get('rank_to', {}).get('value', '')
            promotion_piece = self._get_piece_from_intent(slots.get('promotion_piece', {}).get('value', ''))

            if file_to and rank_to:  # Минимум нужны координаты назначения
                move = ''.join(filter(None, [piece, file_from, rank_from, file_to, rank_to]))
                move_structure = {
                    'piece': piece,
                    'file_from': file_from,
                    'rank_from': rank_from,
                    'file_to': file_to,
                    'rank_to': rank_to,
                    'move': move,
                    'promotion_piece': promotion_piece,
                }

        # Проверяем интент PIECE
        elif 'PIECE' in intents:
            piece = self._get_piece_from_intent(intents['PIECE']['slots']['piece']['value'])
            if piece:
                move_structure = {'piece': piece, 'move': piece}

        return move_structure

    def _get_piece_from_intent(self, piece_value):
        """Преобразует значение фигуры из интента в шахматную нотацию."""
        piece_value = piece_value.lower()
        for piece, values in self.piece_map.items():
            if piece_value in values:
                return piece
        return ''

    def _get_key_(self, request, dict_of_sets):
        # try to get key of dict with has at least one elem in request.lemma
        for key in dict_of_sets:
            current_dict = dict_of_sets[key]
            for value in current_dict:
                elem_list = value.split()  # if there are few words in value
                has_key = len(elem_list) > 0  # true if list is not empty
                for elem in elem_list:
                    has_key = has_key and self._has_lemma_(request, elem)
                if has_key:
                    return key
        return ''

    @staticmethod
    def _has_lemma_(request, lemma):
        """Проверяет наличие леммы в запросе."""
        if isinstance(request, str):
            # Если request - строка, просто проверяем вхождение
            return lemma.lower() in request.lower()
        elif isinstance(request, dict):
            # Если request - словарь (запрос от Алисы), проверяем в nlu.tokens
            if 'request' in request and 'nlu' in request['request'] and 'tokens' in request['request']['nlu']:
                return lemma.lower() in [token.lower() for token in request['request']['nlu']['tokens']]
        return False

    def _get_piece_(self, request):
        return self._get_key_(request, self.piece_map)

    def _get_square(self, request):
        return self._get_file_(request), self._get_rank_(request)

    def _get_file_(self, request):
        file_susp = self._get_key_(request, self.file_map)
        if not file_susp:
            # hm, try extract by own way
            if isinstance(request, str):
                # elem looks like 'эф', request looks like 'эф 5'
                text = request
            else:
                # suggest it is request from user
                text = request.command
            text_wo_digits = re.sub(r'[1-8]', '', text)
            file_susp = self._get_key_(text_wo_digits, self.file_map)
        return file_susp

    @staticmethod
    def _get_rank_(request):
        match = re.search(r'[1-8]', request)
        rank = match[0] if match else ''
        return rank
        # return self._get_key_(request, self.rank_map)

    def _extract_move_from_text(self, request):
        """Извлекает ход из текста запроса."""
        move_structure = {}
        if 'request' not in request or 'command' not in request['request']:
            return move_structure

        command_text = request.get('request', {}).get('command', '')

        command_text = re.sub(
            r'\b(?:' + '|'.join(self.ranks) + r')\b',
            lambda m: self.ranks[m[0].lower()],
            command_text,
            flags=re.IGNORECASE,
        )

        # Получаем фигуру
        piece = self._get_piece_(command_text)
        promotion_piece = ''
        if piece:
            command_text_wo_piece = command_text
            for w in self.piece_map[piece]:
                command_text_wo_piece = re.sub(w, '', command_text_wo_piece)
            promotion_piece = self._get_piece_(command_text_wo_piece)

        # Получаем клетки (файл и ранг)
        square_rex = re.compile(r'[a-zа-яё]+\s*[1-8]', flags=re.IGNORECASE)
        squares = re.findall(square_rex, command_text)

        if not squares:
            return move_structure

        file_to, rank_to = self._get_square(squares[-1])
        file_from, rank_from = '', ''
        if len(squares) > 1:
            file_from, rank_from = self._get_square(squares[0])

            suffix = re.search(r'[1-8]=?([qrbn])$', command_text.strip(), re.IGNORECASE)
            if suffix:
                promotion_piece = suffix[1].upper()

        if not (len(file_to) and len(rank_to)):
            return move_structure

        # Формируем ход: a5, Bc3, Nf3g5
        move = ''.join(filter(None, [piece, file_from, rank_from, file_to, rank_to]))
        move_structure = {
            'piece': piece,
            'file_from': file_from,
            'rank_from': rank_from,
            'file_to': file_to,
            'rank_to': rank_to,
            'promotion_piece': promotion_piece,
            'move': move,
        }
        return move_structure

    def extract_promotion(self, request):
        """Извлекает тип превращения пешки из запроса."""
        if 'request' not in request or 'command' not in request['request']:
            return False, None

        command = request['request']['command'].lower()

        # Проверяем интенты
        intents = self._get_intents_(request)
        if intents and 'PROMOTION' in intents:
            piece = self._get_piece_from_intent(intents['PROMOTION']['slots']['piece']['value'])
            if piece:
                return True, piece

        # Проверяем текст
        for piece, values in self.piece_map.items():
            if any(value in command for value in values):
                return True, piece

        return False, None

    def _extract_castling_move(self, request):
        """Извлекает рокировку из запроса."""
        # Проверяем интенты
        intents = self._get_intents_(request)
        if intents:
            if 'LONG_CASTLING' in intents:
                return True, 'O-O-O'
            if 'SHORT_CASTLING' in intents or 'CASTLING' in intents:
                return True, 'O-O'

        return False, None

    def _find_matching_moves(self, board, move_structure):
        logger.debug(f'_find_matching_moves received: {move_structure}')

        origin = move_structure.get('file_from', '') + move_structure.get('rank_from', '')
        target = move_structure.get('file_to', '') + move_structure.get('rank_to', '')
        if len(origin) == len(target) == 2:
            # SAN обычно опускает исходную клетку, а при рокировке — обе.
            if origin not in chess.SQUARE_NAMES or target not in chess.SQUARE_NAMES:
                return []
            start, end = chess.parse_square(origin), chess.parse_square(target)
            actual = board.piece_at(start)
            named = move_structure.get('piece')
            if not actual or (named and actual.symbol().lower() != named.lower()):
                return []
            promotion = move_structure.get('promotion_piece')
            try:
                kind = chess.PIECE_SYMBOLS.index(promotion.lower()) if promotion else None
                move = board.find_move(start, end, kind)
            except ValueError:
                return []
            return [board.san(move)] if move.to_square == end else []

        legal_moves = [board.san(m) for m in board.legal_moves]
        logger.debug(f'legal_moves: {legal_moves}')

        # extract from user pronounced move
        file_to = move_structure.get('file_to', '')
        rank_to = move_structure.get('rank_to', '')
        file_from = move_structure.get('file_from', '')
        rank_from = move_structure.get('rank_from', '')
        piece = move_structure.get('piece', '')
        promotion_piece = move_structure.get('promotion_piece', '')

        # если явно указали пешку, то мы будем считать piece пустым
        if piece.lower() == 'p':
            piece = ''

        candidate_moves = legal_moves

        # оставим только ходы с file_to и rank_to в составе
        if file_to and rank_to:
            candidate_moves = [move for move in candidate_moves if file_to + rank_to in move]

        if promotion_piece:
            candidate_moves = [move for move in candidate_moves if '=' + promotion_piece in move]
            logger.info(f'candidate_moves filtered by promotion: {candidate_moves}')
        else:
            # Если фигура превращения не указана, но все кандидаты — варианты превращения,
            # выбираем ферзя по умолчанию
            promotion_candidates = [move for move in candidate_moves if '=' in move]
            if promotion_candidates and len(promotion_candidates) == len(candidate_moves):
                candidate_moves = [move for move in candidate_moves if '=Q' in move]
                logger.info(f'candidate_moves: promotion piece not specified, defaulting to queen: {candidate_moves}')

        logger.info(f'candidate_moves: {candidate_moves}')

        pattern = re.compile(
            r"""
            ^
            (?P<piece>[KQRBN])?      # Фигура (K, Q, R, B, N) - опционально
            (?P<file_from>[a-h])?    # Исходная вертикаль (a-h) - опционально
            (?P<rank_from>[1-8])?    # Исходная горизонталь (1-8) - опционально
            x?                       # Символ взятия (опционально)
            (?P<file_to>[a-h])       # Целевая вертикаль (a-h)
            (?P<rank_to>[1-8])       # Целевая горизонталь (1-8)
            (?:=?(?P<promotion_piece>[QRBN]))?  # Превращение (Q, R, B, N) - опционально
            [\+#\!\?]?               # Символы шаха, мата, оценки - опционально
            $
        """,
            re.VERBOSE,
        )

        matching_moves = []

        for m in candidate_moves:
            logger.debug(f'Checking move: {m}')
            match = pattern.fullmatch(m)
            if not match:
                continue

            candidate_move = match.groupdict()

            # Проверяем фигуру
            if candidate_move['piece'] is not None:
                if candidate_move['piece'] != piece:
                    continue
            elif piece:
                # candidate_move['piece'] in None, but piece in not None
                continue

            if candidate_move['file_from'] is not None:
                if file_from and candidate_move['file_from'] != file_from:
                    continue

            if candidate_move['rank_from'] is not None:
                if rank_from and candidate_move['rank_from'] != rank_from:
                    continue

            matching_moves.append(m)

        logger.info(f'_find_matching_moves result: {matching_moves}')

        return matching_moves
