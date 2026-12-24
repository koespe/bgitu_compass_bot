import asyncio
import json
import logging
import re
import urllib.parse
from html import escape
from pathlib import Path
from typing import Optional
from urllib.parse import unquote

import aiohttp
from aiogram import Bot
from aiogram.types import LinkPreviewOptions
from bs4 import BeautifulSoup

from config_reader import config

logger = logging.getLogger(__name__)

DATA_DIR = Path(__file__).absolute().parent.parent / "data"
CACHE_FILE = DATA_DIR / "site_updates_data.json"
VALIDATOR_URL = "https://validator.bgitu.ru/api/siteUpdates"

TARGETS = [
    "https://bgitu.ru/studentu/raspisanie/ochnoe-obuchenie/",
    "https://bgitu.ru/studentu/raspisanie/spo/",
    "https://bgitu.ru/studentu/raspisanie/magistratura/",
]


def normalize_url(url: str) -> str:
    parts = urllib.parse.urlsplit(url)
    path = urllib.parse.quote(parts.path, safe="/%:@!$&'()*+,;=-._~")
    path = re.sub(r"%[0-9a-fA-F]{2}", lambda match: match[0].upper(), path)
    return urllib.parse.urlunsplit(
        (parts.scheme.lower(), parts.netloc.lower(), path, parts.query, "")
    )


def parse_links(html_content: str, base_url: str = "https://bgitu.ru") -> list[str]:
    soup = BeautifulSoup(html_content, "html.parser")
    links = []
    for a_tag in soup.find_all("a", href=True):
        href = a_tag["href"].strip()
        if urllib.parse.urlsplit(href).path.lower().endswith((".xls", ".xlsx")):
            links.append(normalize_url(urllib.parse.urljoin(base_url, href)))
    return list(dict.fromkeys(links))


async def fetch_url(session: aiohttp.ClientSession, url: str) -> Optional[str]:
    try:
        async with session.get(url) as response:
            if response.status == 200:
                return await response.text()
            logger.warning("fetch %s returned HTTP %s", url, response.status)
    except Exception as e:
        logger.warning("fetch %s failed: %s", url, e)
    return None


def load_cache() -> set[str]:
    if not CACHE_FILE.exists():
        return set()
    try:
        with open(CACHE_FILE, "r", encoding="utf-8") as f:
            links = json.load(f)
        if not isinstance(links, list) or not all(isinstance(link, str) for link in links):
            raise ValueError("Expected a list of URLs in site updates cache")
        return {normalize_url(link) for link in links}
    except (ValueError, OSError):
        logger.exception("Cannot read site updates cache; check aborted")
        raise


def save_cache(links: set[str]) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    temporary = CACHE_FILE.with_suffix(".json.tmp")
    with open(temporary, "w", encoding="utf-8") as f:
        json.dump(sorted(links), f, ensure_ascii=False, indent=2)
    temporary.replace(CACHE_FILE)


def filename_from_url(url: str) -> str:
    path = urllib.parse.urlsplit(url).path
    return unquote(path.rsplit("/", 1)[-1])


def build_message_chunk(items: list[str], header: Optional[str] = None) -> str:
    lines = []
    if header:
        lines.append(header)
    for url in items:
        name = filename_from_url(url)
        quoted = escape(normalize_url(url), quote=True)
        lines.append(f'<a href="{quoted}">{escape(name)}</a>')
    return "\n".join(lines)


async def collect_links() -> list[str]:
    async with aiohttp.ClientSession() as session:
        all_links: list[str] = []
        for url in TARGETS:
            content = await fetch_url(session, url)
            if not content:
                continue
            all_links.extend(parse_links(content, url))
        return list(dict.fromkeys(all_links))


async def notify_admin(bot: Bot, new_links: list[str]) -> None:
    header = f"\U0001f4e2 Найдено новых файлов: {len(new_links)}"
    chunk_size = 5
    delay = 1.0
    first = True
    for i in range(0, len(new_links), chunk_size):
        chunk = new_links[i:i + chunk_size]
        text = build_message_chunk(chunk, header=header if first else None)
        await bot.send_message(
            chat_id=config.administration_chat_id,
            text=text,
            parse_mode="HTML",
            link_preview_options=LinkPreviewOptions(is_disabled=True),
        )
        first = False
        if i + chunk_size < len(new_links):
            await asyncio.sleep(delay)


async def notify_validator(new_links: list[str]) -> bool:
    api_key = config.validator_api_key.get_secret_value().strip()
    if not api_key:
        logger.error("VALIDATOR_API_KEY is not configured")
        return False

    files = [
        {"name": filename_from_url(url).rsplit(".", 1)[0], "url": url}
        for url in new_links
    ]
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as session:
            async with session.post(
                    VALIDATOR_URL,
                    json=files,
                    headers={"X-API-Key": api_key},
                    allow_redirects=False,
            ) as response:
                if 200 <= response.status < 300:
                    return True
                logger.warning("Validator returned HTTP %s", response.status)
    except (aiohttp.ClientError, asyncio.TimeoutError):
        logger.exception("Failed to send %d schedule files to validator", len(files))
    return False


async def check_site_updates_and_notify(bot: Bot) -> None:
    """Отправляет новые файлы расписания в чат администрации и валидатор."""
    cached = load_cache()
    current_links = {normalize_url(link) for link in await collect_links()}
    if not current_links:
        return

    new_links = sorted(current_links - cached)

    if new_links:
        await notify_admin(bot, new_links)
        if not await notify_validator(new_links):
            await bot.send_message(
                chat_id=config.administration_chat_id,
                text="⚠️ Не удалось отправить новые файлы в валидатор. "
                     "Загрузите их вручную по ссылкам выше.",
            )

    save_cache(cached | current_links)


async def main():
    async with aiohttp.ClientSession() as session:
        all_links: list[str] = []
        for url in TARGETS:
            content = await fetch_url(session, url)
            if not content:
                print(f"Не удалось получить {url}")
                continue
            links = parse_links(content, url)
            if not links:
                print(f"На странице {url} ссылок не найдено")
                continue
            all_links.extend(links)

        if not all_links:
            print("Ссылок не найдено — сайт недоступен/разметка изменилась")
            return

        print(f"Всего найдено ссылок: {len(all_links)}\n")
        for link in all_links:
            print(link)


if __name__ == "__main__":
    asyncio.run(main())
