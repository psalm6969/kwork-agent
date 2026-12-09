"""Load the offline policy for every local pytest entry point."""
from work.pytest_offline import install


def pytest_configure(config):
    install(config.option.basetemp)
