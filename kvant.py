#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
КВАНТ-6 — эмулятор учебной ЭВМ.  Лабораторная работа № 6.

Это ваш рабочий файл. Он уже запускается, но почти ничего не умеет:
в местах, помеченных  TODO, машину предстоит достроить вам.
Порядок работы — по главам задачника (lab6_student.html):

    глава 1  — Reader, load()                  -> python kvant.py info DEMO.kv6
    глава 2  — decode(), disassemble()         -> python kvant.py dis  DEMO.kv6
    глава 3  — wrap32, деление, стек, step()   -> python kvant.py run  DEMO.kv6 --no-limit
    глава 4  — CALL/RET, куча без сборки, PIX  -> экран вашего картриджа
    глава 5  — скрытые команды X1–X3           -> КОД-1
    глава 6  — сборщик мусора                  -> КОД-2 и послание
    глава 7  — (бонус) ускорение               -> python kvant.py bench BENCH.kv6

Проверка себя:   python test_kvant.py        (или  python test_kvant.py 3  — только глава 3)

Всё, что НЕ помечено TODO, — готовые инструменты: командная строка,
сохранение PNG, печать статистики. Их можно не трогать (но читать полезно).
"""

import hashlib
import os
import sys
import time
from dataclasses import dataclass, field
import matplotlib.pyplot as plt

# Чтобы русские буквы нормально печатались в консоли Windows.
try:
    sys.stdout.reconfigure(encoding='utf-8')
    sys.stderr.reconfigure(encoding='utf-8')
except Exception:
    pass


# ════════════════════════════════════════════════════════════════════════
#  Ошибки
# ════════════════════════════════════════════════════════════════════════

class LoadError(Exception):
    """Файл не является исправным картриджем."""


class VMError(Exception):
    """Машина остановилась с ошибкой (деление на ноль, пустой стек и т. п.)."""


# ════════════════════════════════════════════════════════════════════════
#  ГЛАВА 1.  Загрузчик
# ════════════════════════════════════════════════════════════════════════

MAGIC = b'KVNT'


@dataclass
class Cartridge:
    """Всё, что загрузчик достал из файла."""
    owner: str                  # номер студенческого владельца
    kind: int                   # 0 — основной, 1 — бенчмарк, 2 — экзаменационный
    heap: int                   # ёмкость кучи в слотах
    nglobals: int               # сколько глобальных переменных G[...]
    entry: int                  # точка входа — адрес первой команды
    consts: list = field(default_factory=list)   # пул строк
    code: bytes = b''           # секция кода
    version: tuple = (1, 0)


class Reader:
    """Читает байты по порядку, как курсор в тексте.

    r = Reader(b'\\x00\\x2A\\xFF')
    r.u16()  -> 42      (два байта, старший вперёд)
    r.u8()   -> 255
    """

    def __init__(self, data: bytes):
        self.data = data
        self.pos = 0            # где сейчас курсор

    def take(self, n: int) -> bytes:
        """Вернуть следующие n байтов и сдвинуть курсор. Если байтов не хватает — LoadError."""
        if len(self.data) - self.pos >= n:
            s = self.data[self.pos:self.pos + n]
            self.pos += n
            return s
        raise LoadError(f"Не хватает данных для чтения: попытались взять {n}, а у нас только {len(self.data) - self.pos}")

    def u8(self) -> int:
        """1 байт без знака (0…255)."""
        s = int.from_bytes(self.take(1), 'big')
        return s

    def u16(self) -> int:
        """2 байта без знака, big-endian."""
        s = int.from_bytes(self.take(2), 'big')
        return s

    def u32(self) -> int:
        """4 байта без знака, big-endian."""
        s = int.from_bytes(self.take(4), 'big')
        return s


def load(data: bytes) -> Cartridge:
    """Разобрать картридж (формат — в главе 1 задачника).
    Проверить: длину, сигнатуру KVNT, SHA-256 (последние 32 байта файла).
    При любой проблеме — raise LoadError('понятное сообщение').
    """
    if len(data) < 51:
        raise LoadError("Файл меньше минимума")
    body, digest = data[:-32], data[-32:]
    if not hashlib.sha256(body).digest() == digest:
        raise LoadError("Прикольно, sha256 не совпал")
    r = Reader(body)

    signature = r.take(4)
    if signature != MAGIC:
        raise LoadError("Сигнатура не совпала, меняйте")

    version = (r.u8(), r.u8())
    own_len = r.u8()
    owner = r.take(own_len).decode('utf-8')
    kind = r.u8()
    heap = r.u16()
    nglobals = r.u8()
    entry = r.u16()
    strings = r.u16()
    consts = []
    for s in range(strings):
        strlen = r.u16()
        consts.append(r.take(strlen).decode('utf-8'))
    code_len = r.u32()
    code = r.take(code_len)
    if not len(body) == r.pos:
        raise LoadError("Где-то со строками просчитались")

    return Cartridge(owner, kind, heap, nglobals, entry, consts, code, version)


# ════════════════════════════════════════════════════════════════════════
#  ГЛАВА 2.  Команды и дизассемблер
# ════════════════════════════════════════════════════════════════════════

# Код операции -> (мнемоника, форма операндов).
# Буквы формы:  i — i32 (4 байта со знаком)   b — u8 (1 байт)
#               w — u16 (номер строки/теста)  a — u16 адрес перехода
# Например, CALL имеет форму 'ab': сначала адрес (2 байта), потом n (1 байт).
OPCODES = {
    0x00: ('NOP', ''),     0x01: ('PUSH', 'i'),  0x02: ('POP', ''),
    0x03: ('DUP', ''),     0x04: ('SWAP', ''),
    0x10: ('ADD', ''),     0x11: ('SUB', ''),    0x12: ('MUL', ''),
    0x13: ('DIV', ''),     0x14: ('MOD', ''),    0x15: ('NEG', ''),
    0x18: ('EQ', ''),      0x19: ('LT', ''),     0x1A: ('GT', ''),   0x1B: ('NOT', ''),
    0x20: ('LOAD', 'b'),   0x21: ('STORE', 'b'), 0x22: ('GLOAD', 'b'), 0x23: ('GSTORE', 'b'),
    0x28: ('JMP', 'a'),    0x29: ('JZ', 'a'),    0x2A: ('JNZ', 'a'),
    0x2B: ('CALL', 'ab'),  0x2C: ('RET', ''),    0x2D: ('HALT', ''),
    0x30: ('NEW', ''),     0x31: ('GETF', ''),   0x32: ('SETF', ''),
    0x33: ('LEN', ''),     0x34: ('MEMINFO', 'b'),
    0x38: ('PRINT', ''),   0x39: ('PRINTC', ''), 0x3A: ('PRINTS', 'w'),
    0x3B: ('PIX', ''),     0x3C: ('ASSERT', 'w'),
    0x40: ('X1', ''),      0x41: ('X2', ''),     0x42: ('X3', ''),
}

OPERAND_SIZE = {'i': 4, 'b': 1, 'w': 2, 'a': 2}


def decode(code: bytes, pc: int):
    """Расшифровать одну команду по адресу pc.

    Вернуть кортеж (мнемоника, [операнды], адрес_следующей_команды)
    или None, если такого кода операции нет в OPCODES.

    decode(bytes([0x01, 0, 0, 0, 42]), 0)  ->  ('PUSH', [42], 5)
    decode(bytes([0x2B, 0, 8, 1]), 0)      ->  ('CALL', [8, 1], 4)
    """
    if code[pc] in OPCODES:
        name, f = OPCODES[code[pc]]
        p = pc + 1
        res = []
        for t in f:
            size = OPERAND_SIZE[t]
            if t == 'i':
                s = int.from_bytes(code[p:p+size], signed=True, byteorder="big")
            else:
                s = int.from_bytes(code[p : p + size], byteorder="big")
            res.append(s)
            p += size
        return (name, res, p)
    else:
        return None


def disassemble(cart: Cartridge) -> str:
    """Листинг всего кода в формате главы 2.

    L_0008:
      0008  LOAD    0
      0010  JZ      L_0019
      006C  PRINTS  0    ; 'ПРИВЕТ, КВАНТ-6!\\n'

    Метки L_XXXX — у адресов, на которые ведут переходы/вызовы, и у точки входа.
    Неизвестный байт печатается как  ??      0x40  и разбор идёт дальше со следующего байта.
    """
    opforms = {name: form for name, form in OPCODES.values()}
    labels = {cart.entry}
    pc = 0

    while pc < len(cart.code):
        res = decode(cart.code, pc)
        if res is None:
            pc += 1
            continue
        name, args, p = res
        for l, v in zip(opforms[name], args):
            if l == 'a':
                labels.add(v)
        pc = p
    pc = 0
    dis = []
    while pc < len(cart.code):
        if pc in labels:
            label = f"L_{pc:04X}:"
            if pc == cart.entry:
                label += ("    ; точка входа")
            dis.append(label)
        res = decode(cart.code, pc)
        if res is None:
            dis.append(f"  {pc:04X}  ??      0x{cart.code[pc]:02X}")
            pc += 1
            continue
        name, args, p = res
        parts = []
        for l, v in zip(opforms[name], args):
            parts.append(f"L_{v:04X}" if l == 'a' else str(v))
        operands = ", ".join(parts)

        line = (f"  {pc:04X}  {name:<8}{operands}")
        if name == "PRINTS":
            line += (f"    ; {repr(cart.consts[args[0]])}")
        dis.append(line)
        pc = p

    return '\n'.join(dis) + '\n'


# ════════════════════════════════════════════════════════════════════════
#  ГЛАВА 3.  32-битная арифметика «как в Java»
# ════════════════════════════════════════════════════════════════════════

def wrap32(x: int) -> int:
    """Привести целое Python к 32-битному со знаком (отбросить старшие биты).
    wrap32(2**31) -> -2147483648      wrap32(65536 * 65536) -> 0"""
    f = x & 0xFFFFFFFF
    if f & 0x80000000 != 0:
        f -= 2**32
    return f


def java_div(a: int, b: int) -> int:
    """Частное, округлённое К НУЛЮ:  java_div(-7, 2) -> -3   (а -7 // 2 в Python = -4!)."""
    if b == 0:
        raise VMError("Деление на ноль! ема")
    res = abs(a) // abs(b)
    if (a < 0) != (b < 0):
        res *= -1
    res = wrap32(res)
    return res


def java_mod(a: int, b: int) -> int:
    """Остаток со знаком делимого:  a - b * java_div(a, b).   java_mod(-7, 2) -> -1."""
    if b == 0:
        raise VMError("Деление на ноль! мда")
    res = a - b * java_div(a, b)
    res = wrap32(res)
    return res


# ════════════════════════════════════════════════════════════════════════
#  ГЛАВА 5.  Скрытые команды
# ════════════════════════════════════════════════════════════════════════
# Каждая скрытая команда — функция f(a, b) -> int, результат в 32 битах.
# Когда разгадаете команду, допишите её сюда, например:
#
#     def x1(a, b):
#         return wrap32(...)
#
#     HIDDEN = {'X1': x1}
#
# Пока команды нет в словаре, машина честно останавливается на ней
# с ошибкой «неизвестная команда 0x40».

def x1(a, b): return wrap32(a | b)
def x2(a, b): return wrap32(min(a, b))
def x3(a, b): return (a & 0xFFFFFFFF) >> (31 & b)


HIDDEN = {'X1': x1, 'X2': x2, 'X3': x3}


# ════════════════════════════════════════════════════════════════════════
#  ГЛАВЫ 4 и 6.  Куча и сборщик мусора
# ════════════════════════════════════════════════════════════════════════

class HeapObject:
    """Массив в куче «Кванта». Ссылка на него — это сам объект Python."""
    __slots__ = ('items', 'alive', 'marked')

    def __init__(self, n: int, fill=0):
        self.items = [fill] * n     # элементы: числа или ссылки (HeapObject)
        self.alive = True           # False — объект освобождён сборщиком
        self.marked = False         # пометка для сборщика (глава 6)

    def __repr__(self):
        return f'<объект[{len(self.items)}]{"" if self.alive else " освобождён"}>'


class Heap:
    """Учёт памяти. Объект из n элементов занимает n + 1 слот."""

    def __init__(self, capacity: int, no_limit: bool = False):
        self.capacity = capacity
        self.no_limit = no_limit     # True — ёмкость игнорируется, сборки нет
        self.objects = []            # все созданные и ещё не освобождённые объекты
        self.used = 0                # занято слотов
        self.peak = 0                # максимум used за всё время
        self.gc_count = 0            # сколько раз запускалась сборка
        self.allocated = 0           # сколько объектов создано всего
        self.freed = 0               # сколько объектов освобождено всего
        self.log = []                # история для графика: (номер_команды, used, событие)


    def alloc(self, n: int, vm, fill=0) -> HeapObject:
        """Создать объект из n элементов (правила — глава 4, затем глава 6).

        vm передаётся, чтобы сборщик мог спросить у машины корни (vm.roots())
        и номер текущей команды (vm.steps) для графика.
        """
        if not (1 <= n <= 4096):
            raise VMError('Недопустимый размер')

        if not self.no_limit and self.used + (n + 1) > self.capacity:
            self.collect(vm)
        if not self.no_limit and self.used + (n + 1) > self.capacity:
            raise VMError('OUT OF MEMORY')

        s = HeapObject(n)
        self.used += n + 1
        self.peak = max(self.peak, self.used)
        self.allocated += 1
        self.objects.append(s)
        self.log.append((vm.steps, self.used, 'alloc'))

        return s

    def collect(self, vm):
        self.gc_count += 1
        self.log.append((vm.steps, self.used, 'gc_before'))

        todo = [v for v in vm.roots() if isinstance(v, HeapObject)]
        alive = []
        while todo:
            obj = todo.pop()
            if obj.marked:
                continue
            obj.marked = True
            todo.extend(v for v in obj.items if isinstance(v, HeapObject))
        for obj in self.objects:
            if obj.marked:
                obj.marked = False
                alive.append(obj)
            else:
                obj.alive = False
                self.used -= len(obj.items) + 1
                self.freed += 1
        self.objects = alive
        self.log.append((vm.steps, self.used, 'gc_after'))
        """Сборка мусора «пометка и очистка» (mark & sweep). Глава 6."""


# ════════════════════════════════════════════════════════════════════════
#  ГЛАВЫ 3–6.  Машина
# ════════════════════════════════════════════════════════════════════════

STACK_LIMIT = 1024
FRAME_LIMIT = 256
NLOCALS = 16


class Frame:
    """Кадр вызова функции."""
    __slots__ = ('locals', 'ret', 'base')

    def __init__(self, ret: int, base: int):
        self.locals = [0] * NLOCALS   # L[0] … L[15]
        self.ret = ret                # адрес возврата
        self.base = base              # «дно»: высота стека в момент входа


class VM:
    def __init__(self, cart: Cartridge, hidden=None, heap_capacity=None,
                 no_limit=False, echo=False, trace=False):
        self.cart = cart
        self.code = cart.code
        self.pc = cart.entry
        self.stack = []                           # стек операндов
        self.frames = [Frame(ret=-1, base=0)]     # кадр главной программы
        self.globals = [0] * cart.nglobals
        cap = cart.heap if heap_capacity is None else heap_capacity
        self.heap = Heap(cap, no_limit)
        self.screen = [[0] * 32 for _ in range(32)]   # screen[y][x]
        self.out = []                             # всё, что напечатала программа
        self.steps = 0
        self.halted = False
        self.echo = echo                          # печатать вывод сразу
        self.trace = trace                        # печатать каждую команду (отладка)
        self.hidden = HIDDEN if hidden is None else hidden
        self.handlers = self._build_handlers()

    # ── готовые инструменты ─────────────────────────────────────────────
    def _build_handlers(self):
        """Таблица диспетчеризации: мнемоника -> метод op_<мнемоника>.

        Метод op_push обрабатывает PUSH, op_add — ADD и т. д. Если метода нет,
        команда считается неизвестной. Скрытые команды берутся из self.hidden.
        """
        table = {}
        for name, _form in OPCODES.values():
            method = getattr(self, 'op_' + name.lower(), None)
            if name in ('X1', 'X2', 'X3'):
                if name in self.hidden:
                    table[name] = self._make_hidden(self.hidden[name])
            elif method is not None:
                table[name] = method
            else:
                table[name] = self._not_yet(name)
        return table

    @staticmethod
    def _not_yet(name):
        def handler(args):
            raise NotImplementedError(f'команда {name} — нет метода op_{name.lower()}')
        return handler

    def _make_hidden(self, f):
        def handler(args):
            b = self.pop_int()
            a = self.pop_int()
            self.push(wrap32(f(a, b)))
        return handler

    def write(self, text: str):
        """Вывод программы (PRINT, PRINTC, PRINTS)."""
        self.out.append(text)
        if self.echo:
            print(text, end='', flush=True)

    def output(self) -> str:
        return ''.join(self.out)

    @property
    def frame(self) -> Frame:
        """Текущий кадр."""
        return self.frames[-1]

    def run(self, max_steps=200_000_000):
        while not self.halted:
            if self.steps >= max_steps:
                raise VMError('слишком много шагов — похоже на бесконечный цикл')
            if self.trace:
                print(self.trace_line(), file=sys.stderr)
            self.step()

    def trace_line(self) -> str:
        d = decode(self.code, self.pc)
        what = '??' if d is None else (d[0] + ' ' + ', '.join(map(str, d[1]))).strip()
        top = ', '.join(_short(v) for v in self.stack[-6:])
        return f'{self.steps:>8}  {self.pc:04X}  {what:<18} стек: [{"…, " if len(self.stack) > 6 else ""}{top}]'

    def stats(self) -> str:
        h = self.heap
        return ('=== СТАТИСТИКА ===\n'
                f'команд выполнено:     {self.steps}\n'
                f'сборок мусора:        {h.gc_count}\n'
                f'пик / ёмкость кучи:   {h.peak} / {h.capacity}\n'
                f'занято в конце:       {h.used}\n'
                f'объектов создано:     {h.allocated}\n'
                f'объектов освобождено: {h.freed}\n')

    # ── ГЛАВА 3: стек ───────────────────────────────────────────────────
    def push(self, v):
        """Положить значение на стек. Больше STACK_LIMIT — VMError('переполнение стека')."""
        if len(self.stack) >= STACK_LIMIT:
            raise VMError("переполнение стека")
        self.stack.append(v)

    def pop(self):
        """Снять значение. Если стек не выше дна текущего кадра — VMError('стек пуст')."""
        if len(self.stack) <= self.frame.base:
            raise VMError("Стек пуст")
        return self.stack.pop()

    def pop_int(self) -> int:
        """Снять ЧИСЛО. Если там ссылка — VMError('ожидалось число')."""
        s = self.pop()
        if not isinstance(s, int):
            raise VMError("ожидалось число")
        return s

    def pop_ref(self) -> HeapObject:
        """Снять ССЫЛКУ на живой объект. Число — 'ожидалась ссылка';
        освобождённый объект — 'обращение к освобождённому объекту'."""
        v = self.pop()
        if not isinstance(v, HeapObject):
            raise VMError("ожидалась ссылка")
        if not v.alive:
            raise VMError("обращение к освобожденному объекту")
        return v

    # ── ГЛАВА 3: главный цикл ───────────────────────────────────────────
    def step(self):
        """Выполнить одну команду: выборка -> расшифровка -> исполнение.

        1. Взять pc; расшифровать команду decode(self.code, pc).
           Нет такой команды (None) или для неё нет обработчика в self.handlers —
           VMError(f'pc={pc:04X}: неизвестная команда 0x{байт:02X}').
        2. self.steps += 1;  self.pc = адрес следующей команды
           (переходы потом сами перепишут self.pc).
        3. Вызвать обработчик: self.handlers[мнемоника](операнды).
        4. Если обработчик бросил VMError(msg), перебросить
           VMError(f'pc={pc:04X} {мнемоника}: {msg}') — чтобы было видно, где упало.
        """

        pc = self.pc
        cmd = decode(self.code, pc)
        if cmd is None:
            raise VMError(f"pc={pc:04X}: неизвестная команда 0x{self.code[pc]:02X}")
        name, res, p = cmd
        if name not in self.handlers:
            raise VMError(f"pc={pc:04X}: неизвестная команда 0x{self.code[pc]:02X}")
        self.steps += 1
        self.pc = p
        try:
            self.handlers[name](res)
        except VMError as e:
            raise VMError(f"pc={pc:04X} {name}: {e}") from None

    # ── обработчики команд ──────────────────────────────────────────────
    # Каждый получает список операндов args (может быть пустым).
    # Три уже написаны — по ним видно, как устроены остальные.

    def op_nop(self, args):
        pass

    def op_push(self, args):
        self.push(args[0])

    def op_prints(self, args):
        self.write(self.cart.consts[args[0]])

    def op_halt(self, args):
        self.halted = True



    def _binary(self, f):
        b = self.pop_int()
        a = self.pop_int()
        self.push(wrap32(f(a, b)))

    def op_pop(self, args): self.pop()

    def op_dup(self, args):
        a = self.pop()
        self.push(a)
        self.push(a)

    def op_swap(self, args):
        a = self.pop()
        b = self.pop()
        self.push(a)
        self.push(b)

    def op_add(self, args): self._binary(lambda a, b: a + b)

    def op_sub(self, args): self._binary(lambda a, b: a - b)

    def op_mul(self, args): self._binary(lambda a, b: a * b)

    def op_div(self, args): self._binary(lambda a, b: java_div(a, b))

    def op_mod(self, args): self._binary(lambda a, b: java_mod(a, b))

    def op_neg(self, args):
        a = self.pop_int()
        self.push(wrap32(-a))

    def op_eq(self, args):
        a = self.pop()
        b = self.pop()
        if isinstance(a, HeapObject) or isinstance(b, HeapObject):
            self.push(1 if a is b else 0)
        else:
            self.push(1 if a == b else 0)

    def op_lt(self, args): self._binary(lambda a, b: int(a < b))

    def op_gt(self, args): self._binary(lambda a, b: int(a > b))

    def op_not(self, args):
        a = self.pop_int()
        self.push(1 if a == 0 else 0)

    def op_load(self, args):
        i = args[0]
        if i > 15:
            raise VMError(f'нет локальной переменной L[{i}]')
        self.push(self.frame.locals[i])

    def op_store(self, args):
        i = args[0]
        if i > 15:
            raise VMError(f'нет локальной переменной L[{i}]')
        self.frame.locals[i] = self.pop()

    def op_gload(self, args):
        i = args[0]
        if i >= len(self.globals):
            raise VMError(f'нет глобальной переменной G[{i}]')
        self.push(self.globals[i])

    def op_gstore(self, args):
        i = args[0]
        if i >= len(self.globals):
            raise VMError(f'нет глобальной переменной G[{i}]')
        self.globals[i] = self.pop()

    def op_jmp(self, args): self.pc = args[0]

    def op_jnz(self, args): self.pc = args[0] if not self.pop() == 0 else self.pc

    def op_jz(self, args): self.pc = args[0] if self.pop() == 0 else self.pc

    def op_print(self, args):
        a = int(self.pop_int())
        self.write(str(a))

    def op_printc(self, args):
        a = int(self.pop_int())
        self.write(str(chr(a)))

    def op_assert(self, args):
        if int(self.pop()) == 0:
            raise VMError(f"ASSERT {args[0]}: тест не пройден")



    def op_call(self, args):
        adr, n = args
        if len(self.frames) >= FRAME_LIMIT:
            raise VMError('слишком глубокая рекурсия')
        values = [self.pop() for _ in range(n)]
        values.reverse()
        frame = Frame(ret=self.pc, base=len(self.stack))
        frame.locals[:n] = values
        self.frames.append(frame)
        self.pc = adr

    def op_ret(self, args):
        f = self.frame
        if len(self.frames) == 1:
            raise VMError("RET из главной программы")
        v = self.pop()
        del self.stack[f.base:]
        self.frames.pop()
        self.pc = f.ret
        self.push(v)

    def op_new(self, args):
        n = self.pop_int()
        self.push(self.heap.alloc(n, self))

    def op_len(self, args):
        ref = self.pop_ref()
        self.push(len(ref.items))

    def op_getf(self, args):
        i = self.pop_int()
        ref = self.pop_ref()
        if not (0 <= i < len(ref.items)):
            raise VMError(f"индекс {i} вне границ")
        self.push(ref.items[i])

    def op_setf(self, args):
        v = self.pop()
        i = self.pop_int()
        ref = self.pop_ref()
        if not (0 <= i < len(ref.items)):
            raise VMError(f"индекс {i} вне границ")
        ref.items[i] = v

    def op_meminfo(self, args):
        k = args[0]
        h = self.heap
        if k == 0:
            self.push(h.gc_count)
        elif k == 1:
            self.push(h.used)
        elif k == 2:
            self.push(h.peak)
        elif k == 3:
            self.push(h.capacity)
        else:
            raise VMError(f'MEMINFO: неизвестный номер {k}')

    def op_pix(self, args):
        c = self.pop_int()
        y = self.pop_int()
        x = self.pop_int()
        if not(0 <= y < 32 and 0 <= x < 32 and 0 <= c < 8):
            raise VMError("PIX получил не те цифры")
        self.screen[y][x] = c

    # ── ГЛАВА 6: корни ──────────────────────────────────────────────────
    def roots(self):
        """Все значения, с которых сборщик начинает обход:
        стек операндов, локальные ВСЕХ кадров, глобальные."""
        yield from self.stack
        for i in self.frames:
            yield from i.locals
        yield from self.globals


def _short(v):
    return f'obj[{len(v.items)}]' if isinstance(v, HeapObject) else str(v)


# ════════════════════════════════════════════════════════════════════════
#  Готовые инструменты: экран, график, командная строка
# ════════════════════════════════════════════════════════════════════════

PALETTE = [(0x00, 0x00, 0x00), (0x3b, 0x5b, 0xdb), (0xc2, 0x3b, 0x22), (0x8f, 0x3f, 0xa0),
           (0x2f, 0x9e, 0x44), (0x23, 0xa6, 0xc9), (0xe8, 0xc5, 0x47), (0xf2, 0xf2, 0xee)]


def save_png(screen, path, scale=10):
    """Сохранить экран 32×32 в PNG без сторонних библиотек (zlib + struct)."""
    import struct
    import zlib
    w = h = 32 * scale
    raw = bytearray()
    for y in range(h):
        raw.append(0)
        row = screen[y // scale]
        for x in range(w):
            raw.extend(PALETTE[row[x // scale]])

    def chunk(tag, data):
        c = struct.pack('>I', len(data)) + tag + data
        return c + struct.pack('>I', zlib.crc32(tag + data) & 0xFFFFFFFF)
    png = (b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('>IIBBBBB', w, h, 8, 2, 0, 0, 0))
           + chunk(b'IDAT', zlib.compress(bytes(raw), 9)) + chunk(b'IEND', b''))
    with open(path, 'wb') as f:
        f.write(png)


def plot_heap(log, capacity, path):
    """График занятости кучи (глава 6). По горизонтали — номер команды, по вертикали — used."""
    steps = [i[0] for i in log]
    used = [i[1] for i in log]

    plt.figure(figsize=(12, 8))
    plt.plot(steps, used, label="Занято:")

    plt.xlabel("кол-во команд")
    plt.ylabel("занято слотов кучи")

    plt.grid(True, alpha=0.5)
    plt.legend()
    plt.savefig(path)


BENCH_EXPECTED = 'БЕНЧМАРК: КОЛЛАЦ, N = 5000\nЛУЧШЕЕ n = 3711, ДЛИНА = 237\nСУММА ДЛИН = 387940\n'


def calibrate(n=1_500_000):
    """Эталонная нагрузка «как у интерпретатора»: стек, словарь, вызовы методов.
    Нужна, чтобы сравнивать скорость машин на разных ноутбуках (глава 7). Не меняйте её."""
    stack = []
    push, pop = stack.append, stack.pop
    table = {0: lambda a, b: a + b, 1: lambda a, b: a ^ b}
    x = 1
    t0 = time.perf_counter()
    for i in range(n):
        push(i)
        push(x)
        b = pop()
        a = pop()
        x = table[i & 1](a, b) & 0xFFFF
    return n / (time.perf_counter() - t0)


def read_cartridge(path):
    with open(path, 'rb') as f:
        return load(f.read())


def cmd_info(path):
    with open(path, 'rb') as f:
        data = f.read()
    c = load(data)
    kinds = {0: 'основной', 1: 'бенчмарк', 2: 'экзаменационный'}
    print(f'Файл:           {path} ({len(data)} байт)')
    print(f'Версия формата: {c.version[0]}.{c.version[1]}')
    print(f'Владелец:       {c.owner}')
    print(f'Тип:            {c.kind} ({kinds.get(c.kind, "?")})')
    print(f'Ёмкость кучи:   {c.heap} слотов')
    print(f'Глобальных:     {c.nglobals}')
    print(f'Точка входа:    0x{c.entry:04X}')
    print(f'Длина кода:     {len(c.code)} байт')
    print(f'SHA-256:        совпадает')
    print(f'Пул строк ({len(c.consts)}):')
    for i, s in enumerate(c.consts):
        print(f'  {i:>3}: {s!r}')


def cmd_dis(path, out=None):
    text = disassemble(read_cartridge(path))
    if out:
        with open(out, 'w', encoding='utf-8') as f:
            f.write(text)
        print(f'Листинг записан в {out}')
    else:
        print(text, end='')


def cmd_run(path, no_limit=False, heap=None, out_dir='out', trace=False):
    cart = read_cartridge(path)
    vm = VM(cart, heap_capacity=heap, no_limit=no_limit, echo=True, trace=trace)
    t0 = time.perf_counter()
    try:
        vm.run()
    except VMError as e:
        print(f'\nОШИБКА VM: {e}')
    dt = time.perf_counter() - t0
    print()
    print(vm.stats(), end='')
    print(f'время:                {dt:.2f} с')
    os.makedirs(out_dir, exist_ok=True)
    png = os.path.join(out_dir, f'screen_{cart.owner}.png')
    save_png(vm.screen, png)
    print(f'Экран сохранён: {png}')
    if vm.heap.log and not no_limit:
        plot_heap(vm.heap.log, vm.heap.capacity, os.path.join(out_dir, f'heap_{cart.owner}.png'))
    return vm


def cmd_bench(path, profile=False):
    cart = read_cartridge(path)
    vm = VM(cart)
    print('Бенчмарк запущен, подождите…', flush=True)
    t0 = time.perf_counter()
    if profile:
        import cProfile
        import pstats
        prof = cProfile.Profile()
        prof.enable()
    try:
        vm.run()
    except VMError as e:
        print(f'ОШИБКА VM: {e}')
        return
    dt = time.perf_counter() - t0
    if profile:
        prof.disable()
        pstats.Stats(prof).sort_stats('tottime').print_stats(12)
    print(vm.output(), end='')
    ok = vm.output() == BENCH_EXPECTED
    speed = vm.steps / dt
    calib = calibrate()
    index = speed / calib * 1000
    print(f'\nкоманд: {vm.steps:,}   время: {dt:.2f} с   скорость: {speed:,.0f} команд/с'.replace(',', ' '))
    print(f'ответ верный: {"ДА" if ok else "НЕТ — результат не засчитывается"}')
    print(f'КВАНТ-ИНДЕКС: {index:.0f}' if ok else 'КВАНТ-ИНДЕКС: —')
    print(f'(Python {sys.version.split()[0]}; калибровка {calib:,.0f} оп/с)'.replace(',', ' '))


def main(argv=None):
    import argparse
    p = argparse.ArgumentParser(prog='kvant.py', description='Эмулятор ЭВМ «Квант-6»')
    sub = p.add_subparsers(dest='cmd', required=True)
    s = sub.add_parser('info', help='заголовок и пул строк')
    s.add_argument('file')
    s = sub.add_parser('dis', help='дизассемблер')
    s.add_argument('file')
    s.add_argument('-o', '--out')
    s = sub.add_parser('run', help='запустить картридж')
    s.add_argument('file')
    s.add_argument('--no-limit', action='store_true', help='без ограничения кучи и без сборки')
    s.add_argument('--heap', type=int, help='заменить ёмкость кучи')
    s.add_argument('--out', default='out', help='папка для PNG')
    s.add_argument('--trace', action='store_true', help='печатать каждую команду (в stderr)')
    s = sub.add_parser('bench', help='замер скорости (глава 7)')
    s.add_argument('file')
    s.add_argument('--profile', action='store_true', help='показать, где тратится время')
    a = p.parse_args(argv)
    try:
        if a.cmd == 'info':
            cmd_info(a.file)
        elif a.cmd == 'dis':
            cmd_dis(a.file, a.out)
        elif a.cmd == 'run':
            cmd_run(a.file, a.no_limit, a.heap, a.out, a.trace)
        elif a.cmd == 'bench':
            cmd_bench(a.file, a.profile)
    except LoadError as e:
        print(f'Картридж не загружен: {e}')
        sys.exit(1)
    except FileNotFoundError as e:
        print(f'Нет такого файла: {e.filename}')
        sys.exit(1)
    except NotImplementedError as e:
        print(f'\nЭта часть машины ещё не построена: {e}.\n'
              f'Найдите в kvant.py соответствующий TODO.')
        sys.exit(2)


if __name__ == '__main__':
    main()
