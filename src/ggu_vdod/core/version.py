"""Single source of truth for development build identification."""

MAJOR = 0
MINOR = 5
PATCH = 4
BUILD = 164

PACKAGE_VERSION = f"{MAJOR}.{MINOR}.{PATCH}"
DEVELOPMENT_BUILD_LABEL = f"#{BUILD:03d} Development build : v{PACKAGE_VERSION}"
STATUS_BUILD_LABEL = f"#{BUILD:03d} dev build v{PACKAGE_VERSION}"
