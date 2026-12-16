"""Entry point of the packaged application.
Point d'entrée de l'application empaquetée.

Without arguments, the application opens the web interface.
Sans argument, l'application ouvre l'interface web.
"""

import sys

from mailsortr.cli import main

if __name__ == "__main__":
    sys.exit(main())