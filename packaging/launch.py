"""Entry point for the packaged app. PyInstaller needs a script, not a package."""

import sys

from desktop.app import main

sys.exit(main())
