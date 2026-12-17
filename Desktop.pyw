"""Double-click to start ULTRON NEXT without a terminal."""
import sys
sys.dont_write_bytecode = True

from ultron_next.desktop import main

if __name__ == "__main__":
    main()
