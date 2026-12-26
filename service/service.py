"""rynocrawl's service: python -I service.py [--smoke | --tls-pin | --handoff-cert | --health].

The service is the rynocrawl package beside this file; its docstring says what
it is. This file only finds the package and starts it.
"""

import os
import sys

# -I keeps a script's own directory off sys.path. The package is beside this
# file, and first on the path, so the copy that runs is the one shipped with it.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from rynocrawl.main import main

if __name__ == "__main__":
    main()
