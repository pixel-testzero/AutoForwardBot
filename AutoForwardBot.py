#!/usr/bin/env python3
"""
AutoForwardBot — консольное приложение для Telegram.

Копирует сообщения и файлы любого типа из одного канала в другой БЕЗ метки
«Переслано из...». Работает с публичными и приватными каналами, умеет начинать
с любого сообщения, продолжать с места остановки и автоматически править текст.
Может публиковать в супергруппы с топиками — в любой выбранный топик.

Установка:  pip install -r requirements.txt
Запуск:     python AutoForwardBot.py
"""

import asyncio
import json
import logging
import random
import re
import sys
from datetime import datetime
from pathlib import Path

from rich import box
from rich.align import Align
from rich.console import Console
from rich.markup import escape
from rich.panel import Panel
from rich.prompt import Confirm, Prompt
from rich.table import Table
from rich.text import Text

from telethon import TelegramClient, events, utils
from telethon.errors import (
    ApiIdInvalidError,
    ChannelPrivateError,
    ChatAdminRequiredError,
    ChatForwardsRestrictedError,
    ChatWriteForbiddenError,
    FloodWaitError,
    InviteHashExpiredError,
    InviteHashInvalidError,
    InviteRequestSentError,
    UserAlreadyParticipantError,
    UserBannedInChannelError,
    UsernameInvalidError,
    UsernameNotOccupiedError,
)
from telethon.tl.functions.messages import CheckChatInviteRequest, ImportChatInviteRequest

# Запросы для топиков в разных версиях Telethon лежат в разных модулях
# и принимают чат под разными именами аргумента (peer / channel).
try:
    from telethon.tl.functions.messages import CreateForumTopicRequest, GetForumTopicsRequest
    CHAT_ARG = "peer"
except ImportError:  # более старые версии Telethon
    from telethon.tl.functions.channels import CreateForumTopicRequest, GetForumTopicsRequest
    CHAT_ARG = "channel"
from telethon.tl.types import (
    Channel,
    ChatInvite,
    ChatInviteAlready,
    ChatInvitePeek,
    ForumTopic,
    MessageMediaWebPage,
    PeerChannel,
    UpdateNewChannelMessage,
)

APP_NAME = "AutoForwardBot"
VERSION = "1.1"

BASE_DIR = Path(sys.executable if getattr(sys, "frozen", False) else __file__).resolve().parent
CONFIG_FILE = BASE_DIR / f"{APP_NAME}.json"
SESSION_PATH = str(BASE_DIR / APP_NAME)

DELAY = 9.9        # пауза между отправками (сек.) — защита от флуд-лимитов
ALBUM_WAIT = 2.0   # сколько ждать, пока придут все файлы альбома

logging.getLogger("telethon").setLevel(logging.ERROR)
console = Console()

BANNER_ART = r"""
    _         _        _____                                _ ____        _
   / \  _   _| |_ ___ |  ___|__  _ ____      ____ _ _ __ __| | __ )  ___ | |_
  / _ \| | | | __/ _ \| |_ / _ \| '__\ \ /\ / / _` | '__/ _` |  _ \ / _ \| __|
 / ___ \ |_| | || (_) |  _| (_) | |   \ V  V / (_| | | | (_| | |_) | (_) | |_
/_/   \_\__,_|\__\___/|_|  \___/|_|    \_/\_/ \__,_|_|  \__,_|____/ \___/ \__|
"""


# ============================================================================
#                                  ИНТЕРФЕЙС
# ============================================================================

def _lerp(a, b, t):
    return tuple(int(a[i] + (b[i] - a[i]) * t) for i in range(3))


def gradient_text(lines, start=(0, 200, 255), end=(190, 80, 255)):
    """Горизонтальный градиент по тексту."""
    width = max(len(l) for l in lines) or 1
    out = Text()
    for line in lines:
        for i, ch in enumerate(line):
            r, g, b = _lerp(start, end, i / width)
            out.append(ch, style=f"bold #{r:02x}{g:02x}{b:02x}")
        out.append("\n")
    return out


def show_banner():
    console.clear()
    sys.stdout.write(f"\033]0;{APP_NAME}\007")
    art = [l for l in BANNER_ART.splitlines() if l.strip()]
    console.print()
    console.print(Align.center(gradient_text(art)))
    sub = Text()
    sub.append("◆ ", style="bold magenta")
    sub.append("Автоматическое копирование файлов между каналами Telegram", style="bold white")
    sub.append(" ◆", style="bold magenta")
    console.print(Align.center(sub))
    tag = Text(f"v{VERSION}  •  без метки «Переслано»  •  публичные и приватные каналы  •  топики", style="dim cyan")
    console.print(Align.center(tag))
    console.print()


def info(msg):
    console.print(f"[bold cyan]ℹ[/] {msg}")


def success(msg):
    console.print(f"[bold green]✔[/] {msg}")


def warn(msg):
    console.print(f"[bold yellow]⚠[/] {msg}")


def error(msg):
    console.print(f"[bold red]✖[/] {msg}")


def step(num, total, title):
    console.print()
    console.rule(f"[bold magenta]Шаг {num}/{total}[/] [bold white]{title}[/]", style="magenta")


def ask(label, default=None, password=False, required=True):
    """Запрос строки. Если required — повторяет, пока не введут что-то."""
    while True:
        if default is not None:
            val = Prompt.ask(f"[bold cyan]❯[/] {label}", default=default, password=password)
        else:
            val = Prompt.ask(f"[bold cyan]❯[/] {label}", default="", show_default=False, password=password)
        val = val.strip() if not password else val
        if val or not required:
            return val
        warn("Поле не может быть пустым.")


def menu(title, items):
    """Показывает меню [(ключ, текст), ...] и возвращает выбранный ключ."""
    table = Table(box=None, show_header=False, padding=(0, 1))
    table.add_column(style="bold yellow", justify="right")
    table.add_column()
    for key, text in items:
        table.add_row(f"[{key}]", text)
    console.print(Panel(table, title=f"[bold]{title}[/]", border_style="cyan", box=box.ROUNDED, expand=False))
    return Prompt.ask("[bold cyan]❯[/] Ваш выбор", choices=[k for k, _ in items], show_choices=False)


# ============================================================================
#                              КОНФИГ / НАСТРОЙКИ
# ============================================================================

def load_config():
    try:
        return json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_config(cfg):
    CONFIG_FILE.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")


def default_rules():
    return {
        "case_sensitive": False,
        "drop_if_contains": [],   # не копировать пост, если есть слово
        "remove_lines_with": [],  # удалить строку со словом
        "replace": [],            # [[что, на что], ...]
        "remove_words": [],       # вырезать слова/символы
        "remove_links": False,
        "remove_mentions": False,
        "prepend": "",
        "append": "",
    }


def rules_are_empty(r):
    return not (r["drop_if_contains"] or r["remove_lines_with"] or r["replace"] or r["remove_words"]
                or r["remove_links"] or r["remove_mentions"] or r["prepend"] or r["append"])


# ============================================================================
#                           РЕДАКТИРОВАНИЕ ТЕКСТА
# ============================================================================

def edit_text(text, rules):
    """Применяет правила. Возвращает None, если пост нужно пропустить."""
    text = text or ""
    cs = rules["case_sensitive"]
    flags = 0 if cs else re.IGNORECASE

    def norm(s):
        return s if cs else s.lower()

    for kw in rules["drop_if_contains"]:
        if kw and norm(kw) in norm(text):
            return None

    if rules["remove_lines_with"]:
        kws = [norm(k) for k in rules["remove_lines_with"] if k]
        text = "\n".join(l for l in text.split("\n") if not any(k in norm(l) for k in kws))

    for old, new in rules["replace"]:
        if old:
            text = re.sub(re.escape(old), lambda m, n=new: n, text, flags=flags)

    for word in rules["remove_words"]:
        if word:
            text = re.sub(re.escape(word), "", text, flags=flags)

    if rules["remove_links"]:
        text = re.sub(r"\[([^\]]*)\]\((?:https?://|tg://)[^)]*\)", r"\1", text)  # [текст](url) -> текст
        text = re.sub(r"(?:https?://|tg://|t\.me/)\S+", "", text)
    if rules["remove_mentions"]:
        text = re.sub(r"(?<!\w)@\w{3,}", "", text)

    text = re.sub(r"(\*\*|__|~~|\|\|)\1", "", text)   # пустая разметка после вырезания
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()

    if rules["prepend"]:
        text = f"{rules['prepend']}\n\n{text}" if text else rules["prepend"]
    if rules["append"]:
        text = f"{text}\n\n{rules['append']}" if text else rules["append"]
    return text


def rules_summary(r):
    t = Table(box=box.SIMPLE_HEAD, show_header=True, header_style="bold cyan", expand=False)
    t.add_column("Правило")
    t.add_column("Значение")

    def lst(v):
        return ", ".join(f"«{escape(x)}»" for x in v) if v else "[dim]—[/]"

    t.add_row("Вырезать слова/символы", lst(r["remove_words"]))
    t.add_row("Удалять строки со словами", lst(r["remove_lines_with"]))
    t.add_row("Замены", ", ".join(f"«{escape(a)}» → «{escape(b)}»" for a, b in r["replace"]) or "[dim]—[/]")
    t.add_row("Не копировать посты со словами", lst(r["drop_if_contains"]))
    t.add_row("Убирать ссылки", "[green]да[/]" if r["remove_links"] else "[dim]нет[/]")
    t.add_row("Убирать @упоминания", "[green]да[/]" if r["remove_mentions"] else "[dim]нет[/]")
    t.add_row("Текст в начало", f"«{escape(r['prepend'])}»" if r["prepend"] else "[dim]—[/]")
    t.add_row("Текст в конец", f"«{escape(r['append'])}»" if r["append"] else "[dim]—[/]")
    t.add_row("Учитывать регистр", "[green]да[/]" if r["case_sensitive"] else "[dim]нет[/]")
    return t


def collect_list(title, current):
    console.print(f"\n[bold]{title}[/]")
    if current:
        console.print("Сейчас: " + ", ".join(f"«{escape(x)}»" for x in current))
    console.print("[dim]Вводите по одному значению и жмите Enter. Пустая строка — закончить. "
                  "«-» — очистить список.[/]")
    while True:
        v = Prompt.ask("  [green]+[/]", default="", show_default=False)
        if v == "":
            break
        if v.strip() == "-":
            current.clear()
            info("Список очищен.")
            continue
        current.append(v)


def edit_rules(rules):
    """Интерактивное меню настройки правил правки текста."""
    while True:
        console.print()
        console.print(Panel(rules_summary(rules), title="[bold]Текущие правила правки текста[/]",
                            border_style="magenta", expand=False))
        choice = menu("Правки текста", [
            ("1", "Вырезать слова / символы / эмодзи"),
            ("2", "Удалять строки, содержащие слова"),
            ("3", "Заменить текст (что → на что)"),
            ("4", "Не копировать посты со словами (например, реклама)"),
            ("5", "Переключить: убирать ссылки"),
            ("6", "Переключить: убирать @упоминания"),
            ("7", "Добавлять текст в начало поста"),
            ("8", "Добавлять текст в конец поста"),
            ("9", "Переключить: учитывать регистр букв"),
            ("10", "Проверить правила на тестовом тексте"),
            ("11", "Сбросить все правила"),
            ("0", "Готово"),
        ])
        if choice == "0":
            return rules
        elif choice == "1":
            collect_list("Какие слова/символы вырезать?", rules["remove_words"])
        elif choice == "2":
            collect_list("Строки с какими словами удалять?", rules["remove_lines_with"])
        elif choice == "3":
            console.print("\n[bold]Замены[/] [dim](пустая строка в первом поле — закончить)[/]")
            if rules["replace"] and Confirm.ask("Сначала очистить ранее добавленные замены?", default=False):
                rules["replace"].clear()
            while True:
                old = Prompt.ask("  [green]Что заменить[/]", default="", show_default=False)
                if old == "":
                    break
                new = Prompt.ask("  [green]На что (Enter — удалить)[/]", default="", show_default=False)
                rules["replace"].append([old, new])
        elif choice == "4":
            collect_list("Посты с какими словами НЕ копировать?", rules["drop_if_contains"])
        elif choice == "5":
            rules["remove_links"] = not rules["remove_links"]
        elif choice == "6":
            rules["remove_mentions"] = not rules["remove_mentions"]
        elif choice == "7":
            rules["prepend"] = Prompt.ask("[bold cyan]❯[/] Текст в начало (Enter — отключить)",
                                          default="", show_default=False)
        elif choice == "8":
            rules["append"] = Prompt.ask("[bold cyan]❯[/] Текст в конец (Enter — отключить)",
                                         default="", show_default=False)
        elif choice == "9":
            rules["case_sensitive"] = not rules["case_sensitive"]
        elif choice == "10":
            sample = Prompt.ask("[bold cyan]❯[/] Вставьте тестовый текст (одной строкой)",
                                default="", show_default=False)
            result = edit_text(sample, rules)
            if result is None:
                warn("Такой пост был бы [bold]пропущен[/] (сработало правило «не копировать»).")
            else:
                console.print(Panel(escape(result) or "[dim](пусто)[/]", title="Результат",
                                    border_style="green", expand=False))
        elif choice == "11":
            if Confirm.ask("Сбросить все правила?", default=False):
                rules.clear()
                rules.update(default_rules())


# ============================================================================
#                      РАЗБОР ССЫЛОК И ВЫБОР КАНАЛОВ
# ============================================================================

def parse_invite_hash(text):
    """Достаёт хэш из пригласительной ссылки (t.me/+XXXX, t.me/joinchat/XXXX, tg://join?invite=XXXX)."""
    text = text.strip()
    m = re.search(r"(?:t\.me|telegram\.me|telegram\.dog)/(?:\+|joinchat/)([A-Za-z0-9_-]+)", text)
    if m:
        return m.group(1)
    m = re.search(r"tg://join\?invite=([A-Za-z0-9_-]+)", text)
    if m:
        return m.group(1)
    m = re.fullmatch(r"\+([A-Za-z0-9_-]{10,})", text)
    return m.group(1) if m else None


def parse_public_ref(text):
    """@username / t.me/username / t.me/c/ID[/msg] -> то, что понимает get_entity()."""
    text = text.strip()
    m = re.search(r"(?:t\.me|telegram\.me|telegram\.dog)/c/(\d+)", text)
    if m:
        return PeerChannel(int(m.group(1)))
    m = re.search(r"(?:t\.me|telegram\.me|telegram\.dog)/([A-Za-z][A-Za-z0-9_]{2,})", text)
    if m and m.group(1).lower() not in ("joinchat", "c", "s", "addstickers", "share"):
        return m.group(1)
    m = re.fullmatch(r"@?([A-Za-z][A-Za-z0-9_]{2,})", text)
    if m:
        return m.group(1)
    if re.fullmatch(r"-?\d{5,}", text):
        return int(text)
    return None


def parse_message_ref(text):
    """Ссылка на сообщение или просто номер -> int."""
    text = text.strip().split("?")[0].rstrip("/")
    last = text.split("/")[-1]
    return int(last) if last.isdigit() else None


def entity_username(e):
    uname = getattr(e, "username", None)
    if not uname and getattr(e, "usernames", None):
        uname = e.usernames[0].username
    return uname


def access_label(e):
    u = entity_username(e)
    return f"публичный @{u}" if u else "приватный"


def is_forum(e):
    """Супергруппа с включёнными топиками."""
    return bool(getattr(e, "forum", False))


def kind_label(e):
    if isinstance(e, Channel):
        if e.broadcast:
            return "Канал"
        return "Группа с топиками" if is_forum(e) else "Группа"
    return "Чат"


def describe_entity(e):
    return f"{escape(utils.get_display_name(e))} [dim]({kind_label(e)}, {access_label(e)})[/]"


async def resolve_public(client):
    ref = ask("Введите @username или ссылку (t.me/название)")
    target = parse_public_ref(ref)
    if target is None:
        error("Не получилось распознать ссылку. Пример: @mychannel или https://t.me/mychannel")
        return None
    try:
        with console.status("[cyan]Ищу канал..."):
            return await client.get_entity(target)
    except (UsernameNotOccupiedError, UsernameInvalidError, ValueError):
        error("Такого канала не существует (или у аккаунта нет к нему доступа).")
    except ChannelPrivateError:
        error("Канал приватный, а вы в нём не состоите. Используйте пункт «Приватный канал по ссылке-приглашению».")
    except Exception as e:
        error(f"Ошибка: {escape(str(e))}")
    return None


async def resolve_private(client):
    console.print("[dim]Пригласительная ссылка выглядит так: https://t.me/+AbCdEfGh123 или https://t.me/joinchat/AbCdEf...[/]")
    ref = ask("Вставьте пригласительную ссылку")
    invite = parse_invite_hash(ref)
    if not invite:
        error("Это не похоже на пригласительную ссылку.")
        return None
    try:
        with console.status("[cyan]Проверяю ссылку..."):
            res = await client(CheckChatInviteRequest(invite))
    except (InviteHashExpiredError, InviteHashInvalidError):
        error("Ссылка недействительна или срок её действия истёк.")
        return None
    except Exception as e:
        error(f"Ошибка: {escape(str(e))}")
        return None

    if isinstance(res, (ChatInviteAlready, ChatInvitePeek)):
        success("Вы уже состоите в этом канале.")
        return res.chat

    if isinstance(res, ChatInvite):
        members = f", участников: {res.participants_count}" if getattr(res, "participants_count", None) else ""
        console.print(Panel(f"[bold]{escape(res.title)}[/]{members}\n[dim]Вы пока не состоите в этом канале.[/]",
                            title="Найден приватный канал", border_style="yellow", expand=False))
        if not Confirm.ask("Вступить в него (нужно, чтобы читать/писать)?", default=True):
            return None
        try:
            updates = await client(ImportChatInviteRequest(invite))
        except UserAlreadyParticipantError:
            updates = None
            try:
                again = await client(CheckChatInviteRequest(invite))
                if isinstance(again, (ChatInviteAlready, ChatInvitePeek)):
                    return again.chat
            except Exception:
                pass
        except InviteRequestSentError:
            warn("Заявка на вступление отправлена. Дождитесь одобрения администратором и запустите настройку снова.")
            return None
        except Exception as e:
            error(f"Не удалось вступить: {escape(str(e))}")
            return None
        if updates is not None and getattr(updates, "chats", None):
            success("Вы вступили в канал.")
            return updates.chats[0]
        error("Не удалось получить канал после вступления. Выберите его из списка ваших чатов.")
        return None
    return None


async def resolve_from_dialogs(client):
    with console.status("[cyan]Загружаю ваши каналы и группы..."):
        dialogs = [d for d in await client.get_dialogs() if d.is_channel or d.is_group]
    if not dialogs:
        warn("В аккаунте нет каналов и групп.")
        return None

    query = ""
    while True:
        shown = [d for d in dialogs if query.lower() in (d.name or "").lower()] if query else dialogs
        table = Table(box=box.ROUNDED, border_style="cyan", header_style="bold cyan")
        table.add_column("№", justify="right", style="bold yellow")
        table.add_column("Название")
        table.add_column("Тип")
        table.add_column("Доступ")
        page = shown[:40]
        for i, d in enumerate(page, 1):
            acc = access_label(d.entity)
            table.add_row(str(i), escape(d.name or "—"), kind_label(d.entity),
                          f"[green]{acc}[/]" if acc.startswith("публ") else f"[magenta]{acc}[/]")
        console.print(table)
        if len(shown) > len(page):
            info(f"Показаны первые {len(page)} из {len(shown)}. Введите часть названия, чтобы сузить список.")
        if not shown:
            warn("Ничего не найдено.")
        val = ask("Номер из списка или часть названия для поиска (0 — назад)")
        if val == "0":
            return None
        if val.isdigit() and 1 <= int(val) <= len(page):
            return page[int(val) - 1].entity
        query = val


async def pick_channel(client, role):
    """Универсальный выбор канала: публичный / приватный / из списка."""
    while True:
        choice = menu(f"Какой канал использовать как {role}?", [
            ("1", "Публичный канал — по @username или ссылке t.me/..."),
            ("2", "Приватный канал — по пригласительной ссылке (t.me/+...)"),
            ("3", "Выбрать из списка моих каналов и групп (подходит и для приватных)"),
        ])
        if choice == "1":
            entity = await resolve_public(client)
        elif choice == "2":
            entity = await resolve_private(client)
        else:
            entity = await resolve_from_dialogs(client)

        if entity is None:
            continue
        console.print(f"Выбрано: {describe_entity(entity)}")
        if Confirm.ask("Всё верно?", default=True):
            return entity


async def can_post(client, entity):
    """True/False/None (None — не удалось определить)."""
    try:
        perms = await client.get_permissions(entity)
        if perms.is_creator:
            return True
        if isinstance(entity, Channel) and entity.broadcast:
            return bool(perms.is_admin and perms.post_messages)
        return True  # для групп права зависят от настроек — проверит сама отправка
    except Exception:
        return None


def parse_topic_ref(text):
    """Ссылка на топик (t.me/c/ID/TOPIC[/MSG], t.me/name/TOPIC) или номер -> int."""
    text = text.strip().split("?")[0].rstrip("/")
    m = re.search(r"/c/\d+/(\d+)", text)
    if m:
        return int(m.group(1))
    m = re.search(r"(?:t\.me|telegram\.me)/[A-Za-z]\w+/(\d+)", text)
    if m:
        return int(m.group(1))
    return int(text) if text.isdigit() else None


async def fetch_topics(client, group, query=None):
    res = await client(GetForumTopicsRequest(
        offset_date=0, offset_id=0, offset_topic=0, limit=100, q=query or None, **{CHAT_ARG: group}))
    return [t for t in res.topics if isinstance(t, ForumTopic)]


async def create_topic(client, group):
    title = ask("Название нового топика")
    try:
        res = await client(CreateForumTopicRequest(
            title=title, random_id=random.randrange(-2**63, 2**63), **{CHAT_ARG: group}))
    except Exception as e:
        error(f"Не удалось создать топик (нужны права администратора на управление топиками): {escape(str(e))}")
        return None
    for u in getattr(res, "updates", []):
        if isinstance(u, UpdateNewChannelMessage):
            success(f"Топик «{escape(title)}» создан.")
            return {"id": u.message.id, "title": title}
    error("Топик создан, но не удалось определить его номер. Выберите его из списка.")
    return None


async def pick_topic(client, group):
    """Выбор топика в супергруппе. Возвращает {'id', 'title'} или None (отмена)."""
    query = None
    while True:
        try:
            with console.status("[cyan]Загружаю топики..."):
                topics = await fetch_topics(client, group, query)
        except Exception as e:
            warn(f"Не удалось загрузить список топиков: {escape(str(e))}")
            topics = []

        table = Table(box=box.ROUNDED, border_style="cyan", header_style="bold cyan")
        table.add_column("№", justify="right", style="bold yellow")
        table.add_column("Топик")
        table.add_column("ID", justify="right", style="dim")
        table.add_column("Статус")
        page = topics[:40]
        for i, t in enumerate(page, 1):
            status = "[red]закрыт[/]" if getattr(t, "closed", False) else "[green]открыт[/]"
            name = "General (основной)" if t.id == 1 else t.title
            table.add_row(str(i), escape(name), str(t.id), status)
        console.print(table)
        if not topics:
            warn("Топики не найдены.")
        elif len(topics) >= 100 or len(topics) > len(page):
            info("Показана только часть топиков. Введите часть названия для поиска.")

        console.print("[dim]Введите: номер из списка • часть названия для поиска • ссылку на топик • "
                      "[bold]n[/bold] — создать новый топик • [bold]0[/bold] — назад[/]")
        val = ask("Ваш выбор")
        low = val.lower()
        if val == "0":
            return None
        if low == "n":
            created = await create_topic(client, group)
            if created:
                return created
            continue
        if val.isdigit() and 1 <= int(val) <= len(page):
            t = page[int(val) - 1]
            name = "General" if t.id == 1 else t.title
            if getattr(t, "closed", False):
                warn("Этот топик закрыт — публиковать в него смогут только администраторы.")
            return {"id": t.id, "title": name}
        if "t.me" in low or "telegram.me" in low:
            num = parse_topic_ref(val)
            if num is None:
                error("Не удалось определить номер топика из ссылки.")
                continue
            found = next((t for t in topics if t.id == num), None)
            if found is None:
                try:
                    found = next((t for t in await fetch_topics(client, group) if t.id == num), None)
                except Exception:
                    found = None
            if found is None:
                warn(f"Топик с ID {num} не найден в списке. Проверьте ссылку.")
                if not Confirm.ask("Всё равно использовать этот ID?", default=False):
                    continue
                return {"id": num, "title": f"топик #{num}"}
            return {"id": found.id, "title": "General" if found.id == 1 else found.title}
        query = val  # всё остальное — поисковый запрос по названию


def media_kind(m):
    if m.photo:
        return "фото"
    if m.video_note:
        return "кружок"
    if m.gif:
        return "GIF"
    if m.sticker:
        return "стикер"
    if m.video:
        return "видео"
    if m.voice:
        return "голосовое"
    if m.audio:
        return "аудио"
    if m.document:
        return "файл"
    if m.poll:
        return "опрос"
    if m.geo:
        return "геопозиция"
    if m.contact:
        return "контакт"
    return "сообщение"


async def choose_start(client, source):
    """Возвращает {'mode': 'new'|'id'|'beginning', 'id': int|None}."""
    while True:
        choice = menu("С какого сообщения начать копирование?", [
            ("1", "Только новые посты (старые не трогать)"),
            ("2", "С конкретного сообщения (ссылка на пост или его номер)"),
            ("3", "С самого начала канала (скопировать всё, что есть)"),
        ])
        if choice == "1":
            return {"mode": "new", "id": None}
        if choice == "3":
            return {"mode": "beginning", "id": None}

        console.print("[dim]Ссылку на пост получите так: правый клик по сообщению → «Копировать ссылку».[/]")
        ref = ask("Ссылка на сообщение или его номер")
        num = parse_message_ref(ref)
        if num is None:
            error("Не удалось определить номер сообщения.")
            continue
        try:
            msg = await client.get_messages(source, ids=num)
        except Exception as e:
            error(f"Не удалось прочитать сообщение: {escape(str(e))}")
            continue
        if not msg:
            error(f"Сообщение №{num} не найдено (удалено или номер неверный).")
            continue
        preview = (msg.raw_text or "").replace("\n", " ")[:80]
        console.print(Panel(
            f"№ {num}  •  {msg.date:%d.%m.%Y %H:%M}  •  {media_kind(msg)}\n[dim]{escape(preview) or '(без текста)'}[/]",
            title="Начну копирование с этого сообщения", border_style="green", expand=False))
        if Confirm.ask("Верно?", default=True):
            return {"mode": "id", "id": num}


def start_label(start):
    if start["mode"] == "new":
        return "только новые посты"
    if start["mode"] == "beginning":
        return "с самого начала канала"
    return f"с сообщения №{start['id']}"


# ============================================================================
#                                КОПИРОВАНИЕ
# ============================================================================

class Fatal(Exception):
    pass


class Forwarder:
    def __init__(self, client, source, dest, rules, cfg, premium, topic_id=None):
        self.client, self.source, self.dest = client, source, dest
        # General-топик (id=1) — это обычная отправка без reply_to
        self.reply_to = topic_id if topic_id and topic_id != 1 else None
        self.rules, self.cfg = rules, cfg
        self.caption_limit = 4096 if premium else 1024
        self.lock = asyncio.Lock()
        self.pending = False
        self.copied = self.skipped = self.errors = 0
        self.status = None

    def log(self, icon, style, msg):
        console.print(f"[dim]{datetime.now():%H:%M:%S}[/] [{style}]{icon}[/] {msg}")
        if self.status:
            self.status.update(f"[cyan]Работаю...  скопировано: [bold]{self.copied}[/]  "
                               f"пропущено: {self.skipped}  ошибок: {self.errors}")

    async def send(self, factory, what):
        for _ in range(3):
            try:
                await factory()
                return True
            except FloodWaitError as e:
                self.log("⏳", "yellow", f"Лимит Telegram: жду {e.seconds} сек.")
                await asyncio.sleep(e.seconds + 1)
            except ChatForwardsRestrictedError:
                self.skipped += 1
                self.log("⛔", "yellow", f"{what}: в источнике запрещено копирование контента — пропущено")
                return False
            except (ChatWriteForbiddenError, ChatAdminRequiredError, UserBannedInChannelError):
                raise Fatal("Нет прав публиковать в канале-получателе. Проверьте, что вы администратор с правом публикации.")
            except Exception as e:
                text = str(e)
                if any(k in text for k in ("TOPIC_CLOSED", "TOPIC_DELETED", "TOPIC_ID_INVALID", "TOPIC_NOT_MODIFIED")):
                    raise Fatal("Выбранный топик закрыт, удалён или недоступен. Откройте/создайте топик и запустите заново.")
                self.errors += 1
                self.log("✖", "red", f"{what}: ошибка — {escape(text)}")
                return False
        self.errors += 1
        return False

    async def copy_group(self, messages):
        first = messages[0]
        texts = [edit_text(m.text, self.rules) for m in messages]
        if any(t is None for t in texts):
            self.skipped += 1
            self.log("⤼", "yellow", f"#{first.id}: пропущено правилом «не копировать»")
            return

        has_media = bool(first.media) and not isinstance(first.media, MessageMediaWebPage)
        if has_media:
            for i in range(0, len(messages), 10):  # в альбоме максимум 10 файлов
                chunk = messages[i:i + 10]
                media = [m.media for m in chunk]
                caps = [t[:self.caption_limit] for t in texts[i:i + 10]]
                what = f"#{chunk[0].id}"
                if len(chunk) == 1:
                    ok = await self.send(lambda: self.client.send_file(self.dest, media[0], caption=caps[0], reply_to=self.reply_to), what)
                    label = media_kind(chunk[0]).capitalize()
                else:
                    ok = await self.send(lambda: self.client.send_file(self.dest, media, caption=caps, reply_to=self.reply_to), what)
                    label = f"Альбом ({len(chunk)} шт.)"
                if ok:
                    self.copied += 1
                    self.log("✔", "green", f"#{chunk[0].id}: {label} скопирован")
                await asyncio.sleep(DELAY)
        else:
            if not texts[0]:
                return
            what = f"#{first.id}"
            ok = await self.send(lambda: self.client.send_message(
                self.dest, texts[0][:4096], reply_to=self.reply_to,
                link_preview=isinstance(first.media, MessageMediaWebPage)), what)
            if ok:
                self.copied += 1
                self.log("✔", "green", f"#{first.id}: сообщение скопировано")
            await asyncio.sleep(DELAY)

    async def sync(self):
        """Копирует всё, что новее last_id, строго по порядку, и запоминает прогресс."""
        async with self.lock:
            job = self.cfg["job"]
            group = []

            async def flush():
                nonlocal group
                if group:
                    await self.copy_group(group)
                    job["last_id"] = group[-1].id
                    save_config(self.cfg)
                    group = []

            async for msg in self.client.iter_messages(self.source, min_id=job["last_id"], reverse=True):
                if msg.action:  # служебные сообщения
                    continue
                if group and (not msg.grouped_id or msg.grouped_id != group[0].grouped_id):
                    await flush()
                group.append(msg)
                if not msg.grouped_id:
                    await flush()
            await flush()

    async def on_new(self, event):
        if self.pending:
            return
        self.pending = True
        try:
            await asyncio.sleep(ALBUM_WAIT)  # ждём, пока придут все файлы альбома
        finally:
            self.pending = False
        try:
            await self.sync()
        except Fatal as e:
            error(str(e))
            await self.client.disconnect()

    def summary(self):
        console.print()
        console.print(Panel(
            f"Скопировано: [bold green]{self.copied}[/]   Пропущено: [bold yellow]{self.skipped}[/]   "
            f"Ошибок: [bold red]{self.errors}[/]",
            title="Итоги", border_style="cyan", expand=False))


# ============================================================================
#                                  ЗАПУСК
# ============================================================================

def get_credentials(cfg):
    if cfg.get("api_id") and cfg.get("api_hash"):
        h = cfg["api_hash"]
        console.print(f"Найдены сохранённые данные API: ID [bold]{cfg['api_id']}[/], Hash [bold]{h[:4]}…{h[-4:]}[/]")
        if Confirm.ask("Использовать их?", default=True):
            return int(cfg["api_id"]), cfg["api_hash"]

    console.print(Panel(
        "1. Откройте [bold cyan]https://my.telegram.org[/] и войдите по номеру телефона\n"
        "2. Зайдите в [bold]API development tools[/]\n"
        "3. Создайте приложение (название любое) — вы получите [bold]api_id[/] и [bold]api_hash[/]",
        title="Где взять API ID и API Hash", border_style="yellow", expand=False))
    while True:
        api_id = ask("API ID (число)")
        if api_id.isdigit():
            break
        error("API ID — это число, например 1234567.")
    while True:
        api_hash = ask("API Hash (32 символа)")
        if re.fullmatch(r"[0-9a-fA-F]{32}", api_hash):
            break
        error("API Hash — строка из 32 символов (цифры и буквы a–f).")
    cfg["api_id"], cfg["api_hash"] = int(api_id), api_hash
    save_config(cfg)
    return int(api_id), api_hash


async def login(client):
    await client.start(
        phone=lambda: ask("Номер телефона аккаунта в международном формате (например, +48123456789)"),
        code_callback=lambda: ask("Код, который пришёл в Telegram"),
        password=lambda: Prompt.ask("[bold cyan]❯[/] Пароль двухэтапной защиты", password=True),
    )


def dest_label(dest, topic_title=None):
    label = describe_entity(dest)
    if topic_title:
        label += f"\n[bold magenta]↳ топик:[/] [bold]{escape(topic_title)}[/]"
    return label


def job_summary_panel(source, dest, start, rules, topic_title=None, title="Проверьте настройки"):
    t = Table(box=None, show_header=False, padding=(0, 2))
    t.add_column(style="bold cyan")
    t.add_column()
    t.add_row("Откуда", describe_entity(source))
    t.add_row("Куда", dest_label(dest, topic_title))
    t.add_row("Старт", start_label(start))
    t.add_row("Правки текста", "[dim]не используются[/]" if rules_are_empty(rules) else "[green]включены[/]")
    console.print(Panel(t, title=f"[bold]{title}[/]", border_style="green", expand=False))


async def build_new_job(client, cfg):
    step(1, 4, "Откуда копировать (канал-источник)")
    source = await pick_channel(client, "ИСТОЧНИК")

    step(2, 4, "Куда копировать (канал-получатель)")
    while True:
        dest = await pick_channel(client, "ПОЛУЧАТЕЛЬ")
        if utils.get_peer_id(dest) == utils.get_peer_id(source):
            error("Источник и получатель совпадают — так нельзя.")
            continue
        ok = await can_post(client, dest)
        if ok is False:
            error("У вас нет прав публиковать в этом канале (нужно быть администратором с правом публикации).")
            continue
        if ok is None:
            warn("Не удалось точно проверить права на публикацию. Если их нет, бот сообщит об ошибке при отправке.")
        topic = None
        if is_forum(dest):
            console.print()
            info("Это супергруппа с топиками. Выберите, в какой топик публиковать.")
            topic = await pick_topic(client, dest)
            if topic is None:
                continue  # вернулись назад — выбираем получателя заново
            success(f"Публикую в топик: [bold]{escape(topic['title'])}[/]")
        break

    step(3, 4, "С какого сообщения начать")
    start = await choose_start(client, source)

    step(4, 4, "Правки текста (необязательно)")
    rules = cfg.get("rules") or default_rules()
    rules = {**default_rules(), **rules}
    if not rules_are_empty(rules):
        console.print(Panel(rules_summary(rules), title="Сохранённые правила", border_style="magenta", expand=False))
        if not Confirm.ask("Использовать сохранённые правила?", default=True):
            rules = edit_rules(default_rules()) if Confirm.ask("Настроить правила заново?", default=True) \
                else default_rules()
    elif Confirm.ask("Хотите настроить автоматическую правку текста (вырезать слова, заменить, убрать рекламу)?",
                     default=False):
        rules = edit_rules(rules)

    return source, dest, topic, start, rules


async def initial_last_id(client, source, start):
    if start["mode"] == "id":
        return max(start["id"] - 1, 0)   # сам стартовый пост тоже копируем
    if start["mode"] == "beginning":
        return 0
    latest = await client.get_messages(source, limit=1)
    return latest[0].id if latest else 0


async def main():
    show_banner()
    cfg = load_config()

    console.rule("[bold magenta]Вход в Telegram[/]", style="magenta")
    api_id, api_hash = get_credentials(cfg)

    client = TelegramClient(SESSION_PATH, api_id, api_hash)
    try:
        await login(client)
    except ApiIdInvalidError:
        error("API ID или API Hash неверные. Проверьте их на https://my.telegram.org и запустите заново.")
        cfg.pop("api_id", None)
        cfg.pop("api_hash", None)
        save_config(cfg)
        return

    me = await client.get_me()
    success(f"Вы вошли как [bold]{escape(utils.get_display_name(me))}[/]")
    premium = bool(getattr(me, "premium", False))

    with console.status("[cyan]Загружаю список чатов..."):
        await client.get_dialogs()  # прогрев кэша — нужен для приватных каналов по id

    source = dest = rules = None
    topic = None
    job = cfg.get("job")

    # Продолжить прошлую задачу?
    if job:
        try:
            source = await client.get_entity(job["source_id"])
            dest = await client.get_entity(job["dest_id"])
        except Exception:
            source = dest = None
        if source and dest:
            rules = {**default_rules(), **cfg.get("rules", {})}
            console.print()
            choice = menu("Найдена прошлая задача", [
                ("1", f"Продолжить: {escape(job['source_title'])} → {escape(job['dest_title'])}"
                      + (f" / топик «{escape(job['dest_topic_title'])}»" if job.get("dest_topic_title") else "")
                      + f" (с места остановки, после сообщения №{job['last_id']})"),
                ("2", "Настроить новую задачу"),
            ])
            if choice == "2":
                source = dest = None

    if not (source and dest):
        source, dest, topic, start, rules = await build_new_job(client, cfg)
        cfg["rules"] = rules
        last_id = await initial_last_id(client, source, start)
        cfg["job"] = {
            "source_id": utils.get_peer_id(source), "source_title": utils.get_display_name(source),
            "dest_id": utils.get_peer_id(dest), "dest_title": utils.get_display_name(dest),
            "dest_topic_id": topic["id"] if topic else None,
            "dest_topic_title": topic["title"] if topic else None,
            "start": start, "last_id": last_id,
        }
        job_summary_panel(source, dest, start, rules, topic["title"] if topic else None)
        if not Confirm.ask("Запустить копирование?", default=True):
            info("Отменено. Настройки не применены.")
            await client.disconnect()
            return
        save_config(cfg)
    else:
        job_summary_panel(source, dest, cfg["job"]["start"], rules,
                          cfg["job"].get("dest_topic_title"), title="Продолжаем прошлую задачу")
        if Confirm.ask("Изменить правила правки текста?", default=False):
            rules = edit_rules(rules)
            cfg["rules"] = rules
            save_config(cfg)

    fwd = Forwarder(client, source, dest, rules, cfg, premium, cfg["job"].get("dest_topic_id"))
    client.add_event_handler(fwd.on_new, events.NewMessage(chats=[source]))

    console.print()
    console.rule("[bold green]Работаю[/]", style="green")
    info("Для остановки нажмите [bold]Ctrl+C[/]. Прогресс сохраняется — при следующем запуске продолжу с этого места.\n")

    try:
        with console.status("[cyan]Работаю...", spinner="dots") as status:
            fwd.status = status
            await fwd.sync()
            fwd.log("★", "magenta", "История обработана. Слежу за новыми постами...")
            await client.run_until_disconnected()
    except Fatal as e:
        error(str(e))
    except (asyncio.CancelledError, KeyboardInterrupt):
        pass
    except (ChannelPrivateError, ValueError) as e:
        error(f"Нет доступа к каналу-источнику: {escape(str(e))}")
    finally:
        fwd.status = None
        fwd.summary()
        try:
            await client.disconnect()
        except Exception:
            pass


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
    console.print("\n[bold magenta]До встречи![/] 👋")
