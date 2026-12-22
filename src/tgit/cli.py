"""Command-line entry point. Subcommands get added milestone by milestone."""

import argparse

from tgit import __version__


def main(argv=None):
    parser = argparse.ArgumentParser(prog="tgit")
    parser.add_argument("--version", action="version", version=f"tgit {__version__}")
    parser.parse_args(argv)
    parser.print_help()
    return 1
