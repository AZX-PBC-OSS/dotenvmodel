"""Shared constants for dotenvmodel."""

LOGGER_NAME = "dotenvmodel"

# Mask rendered in place of a secret value on error and ``repr`` paths.
# Kept identical to ``SecretStr``'s display form so every masked surface
# reads the same, whichever kind of sensitive field produced it.
SENSITIVE_MASK = "**********"
