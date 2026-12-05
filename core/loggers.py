"""Drop-in Django LOGGING config.

Place at: <project_root>/core/loggers.py
Usage in settings.py:
    from .loggers import LOGGING
"""

from pathlib import Path

# <project_root>/core/loggers.py → project root
_BASE_DIR = Path(__file__).resolve().parent.parent
_LOG_DIR = _BASE_DIR / "log"
_LOG_DIR.mkdir(parents=True, exist_ok=True)

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "verbose": {
            "format": "{levelname} {asctime} {module} {process:d} {thread:d} {message}",
            "style": "{",
        },
        "simple": {
            "format": "{asctime} {message}",
            "style": "{",
        },
    },
    "handlers": {
        "console": {
            "level": "DEBUG",
            "class": "logging.StreamHandler",
            "formatter": "verbose",
        },
        "debug_file": {
            "level": "DEBUG",
            "class": "logging.FileHandler",
            "filename": _LOG_DIR / "debug.log",
            "formatter": "verbose",
        },
        "error_file": {
            "level": "DEBUG",
            "class": "logging.FileHandler",
            "filename": _LOG_DIR / "error.log",
            "formatter": "verbose",
        },
        "sql_file": {
            "level": "DEBUG",
            "class": "logging.FileHandler",
            "filename": _LOG_DIR / "sql.log",
            "formatter": "simple",
        },
    },
    "loggers": {
        "django.db.backends": {
            "handlers": ["sql_file"],
            "level": "DEBUG",
            "propagate": False,
        },
        "django": {
            "handlers": ["debug_file"],
            "level": "DEBUG",
            "propagate": True,
        },
        # Domyślny logging Django przy DEBUG=False wysyła 500 tylko mailem
        # do ADMINS (pusta lista = cisza). Traceback ma iść na stderr (gunicorn)
        # i do log/error.log.
        "django.request": {
            "handlers": ["error_file", "console"],
            "level": "ERROR",
            "propagate": False,
        },
        "error_logger": {
            "handlers": ["error_file"],
            "level": "DEBUG",
            "propagate": True,
        },
        "core": {
            "handlers": ["debug_file", "console"],
            "level": "DEBUG",
            "propagate": True,
        },
        "apps": {
            "handlers": ["debug_file", "console"],
            "level": "DEBUG",
            "propagate": True,
        },
    },
}
