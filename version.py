"""App version. Bump APP_VERSION for every release; the GitHub tag must be "v" + this number."""
APP_VERSION = "0.1.0"

# "owner/repo", for the update check. The GitHub build writes build_info.py; local builds have none.
try:
    from build_info import GITHUB_REPO
except ImportError:
    GITHUB_REPO = ""
