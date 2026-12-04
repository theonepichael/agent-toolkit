import os
from unittest.mock import patch


def _keeps_home(argv_env: dict[str, str]) -> None:
    patch.dict(os.environ, {**argv_env, "HOME": os.environ["HOME"]}, clear=True)


def _does_not_clear() -> None:
    patch.dict(os.environ, {}, clear=False)


def _other_mapping() -> None:
    patch.dict({"BACKEND_RUNNERS": {}}, {}, clear=True)
