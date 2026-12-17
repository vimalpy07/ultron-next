from dataclasses import dataclass, field
from pathlib import Path
import os
from sqlalchemy.engine import make_url


_OWNER_FILE = Path(__file__).resolve().parent.parent / "owner.local.txt"


def _owner():
    """Explicit environment, then private project setting, then a fresh-install default."""
    if "NEXT_OWNER" in os.environ:
        return os.environ["NEXT_OWNER"]
    try:
        with _OWNER_FILE.open(encoding="utf-8-sig") as source:
            text = source.read(64)
    except FileNotFoundError:
        return "Owner"
    except (OSError, UnicodeError):
        raise ValueError("Cannot read local owner setting.") from None
    value = text.removesuffix("\n")
    if not value or value != value.strip() or not value.isprintable() or len(value) > 60:
        raise ValueError("Invalid local owner setting.")
    return value


@dataclass(frozen=True)
class Settings:
    database: str = field(repr=False)
    token: str = field(repr=False)
    owner: str = field(default_factory=_owner, repr=False)
    tick: float = 1.0
    ollama_model: str = ""
    gemini_model: str = ""
    gemini_key: str = field(default="", repr=False)
    cloud: bool = False

    def __post_init__(self):
        if len(self.token) < 32 or not self.token.isascii() or any(c.isspace() for c in self.token):
            raise ValueError("Set NEXT_TOKEN to a private random token of at least 32 ASCII characters.")
        if not self.owner.strip() or len(self.owner) > 60 or not 0.1 <= self.tick <= 60:
            raise ValueError("Invalid owner or scheduler interval.")
        try:
            url = make_url(self.database)
        except Exception:
            raise ValueError("Invalid NEXT_DATABASE_URL.") from None
        if url.drivername == "sqlite":
            path = Path(url.database or "")
            if not path.is_absolute() or path.suffix != ".sqlite3" or url.query:
                raise ValueError("Use an absolute path to a dedicated .sqlite3 file.")
        elif url.drivername not in {"postgresql", "postgresql+psycopg2"} or not url.database:
            raise ValueError("Use SQLite or a dedicated PostgreSQL database.")
        if self.cloud and not (self.gemini_key and self.gemini_model):
            raise ValueError("Cloud mode requires NEXT_GEMINI_KEY and NEXT_GEMINI_MODEL.")

    @classmethod
    def load(cls):
        root = Path(os.getenv("LOCALAPPDATA") or Path.home()) / "ULTRON_NEXT"
        default = "sqlite:///" + (root / "core.sqlite3").as_posix()
        return cls(
            database=os.getenv("NEXT_DATABASE_URL", default),
            token=os.getenv("NEXT_TOKEN", ""),
            tick=float(os.getenv("NEXT_TICK_SECONDS", "1")),
            ollama_model=os.getenv("NEXT_OLLAMA_MODEL", "").strip(),
            gemini_model=os.getenv("NEXT_GEMINI_MODEL", "").strip(),
            gemini_key=os.getenv("NEXT_GEMINI_KEY", ""),
            cloud=os.getenv("NEXT_ALLOW_CLOUD", "0") == "1",
        )
