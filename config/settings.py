"""Настройки окружения и имена моделей.

Единственное место, где читаются переменные окружения и задаются значения
по умолчанию для моделей. Остальные модули импортируют значения отсюда.
"""

from __future__ import annotations

import logging
import os
import sys
from collections.abc import Mapping
from pathlib import Path

from dotenv import dotenv_values, load_dotenv

# Корень репозитория: файл лежит в <корень>/config/settings.py.
_REPO_ROOT: Path = Path(__file__).resolve().parent.parent
_ENV_PATH: Path = _REPO_ROOT / ".env"

# Значения из .env нужны и при импорте в REPL/тестах: имена моделей и адрес
# API не являются секретами. Секреты подхватываются при запуске приложения.
_FILE_VALUES: Mapping[str, str | None] = dotenv_values(_ENV_PATH)


def _is_application_run() -> bool:
    """True, если код запущен скриптом приложения из репозитория.

    При ``python -c``, в REPL и тестах секреты из .env не подмешиваются:
    require_* должны видеть только явно заданное окружение, иначе проверка
    отсутствия переменной не сработает.
    """
    main_file = getattr(sys.modules.get("__main__"), "__file__", None)
    if not main_file:
        return False
    try:
        main_path = Path(main_file).resolve()
        relative = main_path.relative_to(_REPO_ROOT)
    except (OSError, ValueError):
        return False
    if not main_path.is_file() or not relative.parts:
        return False
    return relative.parts[0] not in {".venv", "tests"}


def load_env() -> None:
    """Загрузить .env в os.environ; уже заданные переменные имеют приоритет."""
    load_dotenv(dotenv_path=_ENV_PATH, override=False)


if _is_application_run():
    load_env()


def _env_or_none(name: str) -> str | None:
    """Вернуть непустое значение из окружения или из .env, иначе None."""
    value = os.getenv(name)
    if value is None or not value.strip():
        value = _FILE_VALUES.get(name)
    if value is None or not value.strip():
        return None
    return value


def _env_or_default(name: str, default: str) -> str:
    """Вернуть значение переменной окружения или значение по умолчанию."""
    value = _env_or_none(name)
    return value if value is not None else default


logger = logging.getLogger(__name__)

# Провайдер выбирается окружением; неизвестное значение безопасно ведёт к Kimi.
_PROVIDER = _env_or_default("LLM_PROVIDER", "kimi").strip().lower()
if _PROVIDER not in {"kimi", "openai", "openrouter"}:
    logger.warning("Недопустимое значение LLM_PROVIDER; используется kimi")
    _PROVIDER = "kimi"
LLM_PROVIDER: str = _PROVIDER

# Имена моделей можно переопределить через окружение или .env.
_DEFAULT_MODEL = {
    "kimi": "kimi-for-coding",
    "openai": "gpt-5-mini",
    "openrouter": "deepseek/deepseek-v4.1-flash",
}[LLM_PROVIDER]
MODEL_TEXT: str = _env_or_default("MODEL_TEXT", _DEFAULT_MODEL)
MODEL_VISION: str = _env_or_default("MODEL_VISION", _DEFAULT_MODEL)
MODEL_STT: str = _env_or_default("MODEL_STT", "")

# Адреса OpenAI-совместимых API.
KIMI_BASE_URL: str = _env_or_default("KIMI_BASE_URL", "https://api.kimi.ai/coding/v1")
OPENAI_BASE_URL: str = _env_or_default("OPENAI_BASE_URL", "https://api.openai.com/v1")
OPENROUTER_BASE_URL: str = "https://openrouter.ai/api/v1"

# Ключ берётся только из окружения: в файле нет ни значения, ни значения
# по умолчанию. Обязательность проверяет require_kimi_key().
KIMI_API_KEY: str | None = os.getenv("KIMI_API_KEY") or None


def admin_ids() -> set[int]:
    """Вернуть ID администраторов из ADMIN_IDS, разделённых запятыми или пробелами."""
    raw_value = os.getenv("ADMIN_IDS", "")
    return {
        int(part)
        for part in raw_value.replace(",", " ").split()
        if part.removeprefix("-").isdecimal()
    }


def is_admin(user_id: int) -> bool:
    """Админ определяется только окружением, а не ролью в базе."""
    return user_id in admin_ids()


def _require_env(name: str) -> str:
    """Вернуть обязательную переменную окружения или упасть с её именем.

    В тексте ошибки называется только имя переменной; значение и его части
    не выводятся.
    """
    value = os.getenv(name)
    if value is None or not value.strip():
        raise RuntimeError(
            f"Не задана обязательная переменная окружения {name}. "
            "Добавьте её в файл .env в корне проекта."
        )
    return value


def require_token() -> str:
    """Токен Telegram-бота (переменная TOKEN)."""
    return _require_env("TOKEN")


def require_max_token() -> str:
    """Токен MAX-бота (переменная MAX_TOKEN)."""
    return _require_env("MAX_TOKEN")


def require_openai_key() -> str:
    """Ключ OpenAI-совместимого API (переменная OPENAI_API_KEY)."""
    return _require_env("OPENAI_API_KEY")


def require_openrouter_key() -> str:
    """Ключ OpenRouter API (переменная OPENROUTER_API_KEY)."""
    return _require_env("OPENROUTER_API_KEY")


def require_kimi_key() -> str:
    """Ключ Kimi API (переменная KIMI_API_KEY).

    В тексте ошибки называется только имя переменной, значение не выводится.
    """
    return _require_env("KIMI_API_KEY")


def openai_base_url() -> str | None:
    """Необязательный адрес OpenAI-совместимого API.

    Возвращает None, если переменная OPENAI_BASE_URL не задана или пуста;
    иначе значение для передачи в AsyncOpenAI(base_url=...).
    """
    return _env_or_none("OPENAI_BASE_URL")
