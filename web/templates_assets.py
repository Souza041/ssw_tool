from functools import lru_cache
from hashlib import sha256
from pathlib import Path

from fastapi.templating import Jinja2Templates as FastAPITemplates

_ROOT = Path(__file__).resolve().parents[1]
_STATIC_DIRS = {
    "static": _ROOT / "web/static",
    "incidentes-static": _ROOT / "modules/incidentes/static",
    "metricas-static": _ROOT / "modules/metricas/static",
}


@lru_cache(maxsize=256)
def _content_hash(path: Path, signature: tuple[int, ...]) -> str:
    # The signature invalidates the memoized digest after edits or replacement.
    return sha256(path.read_bytes()).hexdigest()


def asset_url(url: str) -> str:
    mount, _, name = url.removeprefix("/").partition("/")
    root = _STATIC_DIRS.get(mount)
    if root is None or not name:
        raise ValueError(f"Unknown static asset: {url}")
    path = (root / name).resolve()
    if not path.is_relative_to(root.resolve()):
        raise ValueError(f"Invalid static asset path: {url}")
    stat = path.stat()
    signature = (stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size, stat.st_ino)
    return f"{url}?v={_content_hash(path, signature)}"


class Jinja2Templates(FastAPITemplates):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.env.globals["asset_url"] = asset_url
