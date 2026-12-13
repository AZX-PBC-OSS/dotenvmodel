"""Shared constants for dotenvmodel."""

from typing import Final

LOGGER_NAME = "dotenvmodel"

# Mask rendered in place of a secret value on error and ``repr`` paths.
# Kept identical to ``SecretStr``'s display form so every masked surface
# reads the same, whichever kind of sensitive field produced it.
SENSITIVE_MASK = "**********"

# Diagnostic used when alias-resolution details may contain a sensitive
# annotation's Literal members or metadata. The alias chain remains available
# separately on TypeAliasResolutionError.
SENSITIVE_ALIAS_RESOLUTION_ERROR: Final[str] = (
    "type alias resolution failed; details were redacted because the field is sensitive"
)

# The process-environment variables that steer ``load()``'s behavior knobs
# (explicit argument > env var > default). Every read site names them through
# these constants, and ``DOTENV_KNOB_VARS`` is the one set a test-isolation
# helper scrubs, so the two can never drift apart.
ENV: Final[str] = "ENV"
DOTENV_DIR: Final[str] = "DOTENV_DIR"
DOTENV_OVERRIDE: Final[str] = "DOTENV_OVERRIDE"
DOTENV_READ_DOTFILES: Final[str] = "DOTENV_READ_DOTFILES"
DOTENV_READ_ENVIRON: Final[str] = "DOTENV_READ_ENVIRON"
DOTENV_LOAD_LOCAL: Final[str] = "DOTENV_LOAD_LOCAL"

#: Every env var that resolves a ``load()`` behavior knob.
DOTENV_KNOB_VARS: Final[frozenset[str]] = frozenset(
    {
        ENV,
        DOTENV_DIR,
        DOTENV_OVERRIDE,
        DOTENV_READ_DOTFILES,
        DOTENV_READ_ENVIRON,
        DOTENV_LOAD_LOCAL,
    }
)
