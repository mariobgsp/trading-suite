# Trading Suite Linux

![The Trading Suite desk in the Linux app window](images/desk.png)

A small native Linux window for the Trading Suite desk. It loads the same
vanilla pages the browser gets, and looks after the local servers so you
never have to: if the Rust core (:5173) and the Python backend (:8000) are
not answering, the app starts them; if you already started them from a
terminal, the app just talks to them and leaves them running when it quits.
Servers the app itself started are stopped with it.

## Build and run

From the repo root, the runner builds and opens it:

```sh
./trading-suite linux
```

Or by hand:

```sh
cd linux
bin/build                     # cmake into build/
./build/trading-suite-linux   # or: ./build/trading-suite-linux check --json
```

To put it in the Omarchy app launcher (Super + Space) for this user:

```sh
cd linux && bin/build && cmake --install build --prefix ~/.local
```

The app needs the checkout's Python environment
(`backend/.venv`, from `backend/requirements.txt`) and the Rust core
binary (`./trading-suite build`). It finds the checkout by
`TRADING_SUITE_ROOT`, then `~/Projects/trading-suite`, then by walking up
from the executable and the working directory looking for
`backend/app/main.py` plus `frontend-native/index.html`.

## Command line

| Command | Does |
| --- | --- |
| `trading-suite-linux` | Open the window (starts the servers if needed) |
| `trading-suite-linux check` | Exit 0 when both servers answer, 1 otherwise |
| `trading-suite-linux check --json` | Same, as one JSON object on stdout |
| `trading-suite-linux --version` | Print the version |

## Shortcuts

| Keys | Action |
| --- | --- |
| Ctrl+R, F5 | Reload the page |
| F1 | Show or hide the shortcuts |
| Ctrl+Q | Quit |

## Tests

```sh
bin/test
```

Builds, then runs the test suite offscreen: checkout discovery, the health
probe, the theme and translator, the translation catalogs, the real window
(including a WebEngine load of a served page), and QML warning checks.
