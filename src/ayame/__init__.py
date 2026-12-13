from importlib.metadata import version

# Read from the installed package, so pyproject.toml is the only place to bump it.
__version__ = version("ayame")
PROJECT_URL = "https://github.com/suzuna/ayame"
