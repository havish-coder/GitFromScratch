"""Makes `python -m tgit` run the same entry point as the `tgit` command."""

from tgit.cli import main

raise SystemExit(main())
