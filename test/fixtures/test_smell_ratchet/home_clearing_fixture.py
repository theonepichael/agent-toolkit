import os
from unittest.mock import patch


def _missing_home() -> None:
    # Offender: clears the whole environment, dropping the sandbox HOME.
    patch.dict(os.environ, {}, clear=True)


def _omitted_mapping() -> None:
    # Offender: no mapping at all, so the clear leaves HOME removed.
    patch.dict(os.environ, clear=True)


def _overridable_home(argv_env: dict[str, str]) -> None:
    # Offender: HOME is set, then **argv_env can overwrite it.
    patch.dict(os.environ, {"HOME": os.environ["HOME"], **argv_env}, clear=True)
