# Python PEP 8 Coding Style

Follow [PEP 8](https://peps.python.org/pep-0008/) for Python code in this repository.
The goal is readable, predictable, and consistent code.

## DO

### Indentation and line length

- Use 4 spaces per indentation level.
- Never mix tabs and spaces.
- Keep lines to 100 characters. PEP 8 recommends 79 characters, but 100 is
  a deliberate repository choice to improve readability on modern displays
  while keeping lines comfortably bounded. Use the repository default rather
  than silently switching limits.

```python
def calculate_total(
    first_item: float,
    second_item: float,
    third_item: float,
) -> float:
    return first_item + second_item + third_item
```

### Imports

- Put imports at the top of the file.
- Use one import per line.
- Group imports as standard library, third-party, and local application imports, separated by blank lines.
- Sort imports alphabetically within each group.

```python
import os
import sys

import requests

from my_app import utils
```

### Naming

- Use `snake_case` for variables and functions.
- Use `UPPER_SNAKE_CASE` for constants.
- Use `PascalCase` (CapWords) for classes.
- Use a leading underscore for internal/private names.

```python
MAX_TRIES = 3


def get_user(user_id: int) -> str:
    user_name = "Alex"
    return user_name
```

### Whitespace

- Use one space around assignment and comparison operators.
- Do not add spaces immediately inside parentheses, brackets, or braces.
- Do not add spaces before commas or colons.
- Do not add spaces around `=` in keyword arguments or default parameter values.

```python
items = [1, 2, 3]
result = items[0]
message = format_value(value=items[0], suffix="!")
```

### Blank lines

- Use 2 blank lines around top-level functions and classes.
- Use 1 blank line between methods inside a class.
- Use blank lines sparingly inside functions to separate logical steps.

```python
class Greeter:
    def __init__(self, name: str) -> None:
        self.name = name

    def say_hello(self) -> str:
        return f"Hello, {self.name}"


def main() -> None:
    greeter = Greeter("Sam")
    print(greeter.say_hello())
```

### Comparisons and truthiness

- Compare against `None` with `is` or `is not`.
- Use direct truthiness checks for sequences and booleans.

```python
if value is None:
    return

if items:
    process(items)

if is_ready:
    start()
```

### Exceptions and interfaces

- Add type hints for public interfaces.
- Use docstrings for public modules, classes, and functions when behavior is not obvious.
- Handle exceptions narrowly and let callers handle errors that they can meaningfully recover from.

```python
def load_items(path: str) -> list[str]:
    """Load one item per line from path."""
    with open(path, encoding="utf-8") as source:
        return [line.strip() for line in source if line.strip()]
```

## DON'T

- Don't use tabs or mix tabs and spaces.
- Don't use single-letter names except conventional short-lived values such as loop counters.
- Don't use wildcard imports.
- Don't catch `Exception` or `BaseException` without a specific reason.
- Don't compare against `None` using `==` or `!=`.
- Don't compare booleans to `True` or `False`, or compare sequence length directly to zero.
- Don't put executable code at import time unless it is necessary and clearly guarded.
- Don't add comments that merely repeat the code.
- Don't leave debugging print statements or unused imports in committed code.

```python
# Avoid
from module import *

if value == None:
    pass

if len(items) > 0:
    pass

if is_ready == True:
    pass

try:
    run()
except Exception:
    pass

# Prefer
if value is None:
    pass

if items:
    process(items)

if is_ready:
    start()

try:
    run()
except OSError as error:
    logger.warning("Run failed: %s", error)
```

## Complete example

```python
"""Fetch and display the current status of a remote service."""

import logging

import requests

DEFAULT_TIMEOUT = 10
SERVICE_URL = "https://httpbin.org/status/200"

logger = logging.getLogger(__name__)


def check_service(url: str, timeout: int = DEFAULT_TIMEOUT) -> bool:
    """Return True if the service responds with HTTP 200."""
    try:
        response = requests.get(url, timeout=timeout)
        return response.status_code == 200
    except requests.RequestException as exc:
        logger.error("Request failed: %s", exc)
        return False


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    is_up = check_service(SERVICE_URL)
    status = "online" if is_up else "offline"
    print(f"Service is {status}")


if __name__ == "__main__":
    main()
```

## Automation

Use a formatter and linter such as Ruff where available. Ruff formatting can be used
for whitespace and wrapping, while linting catches issues such as unused imports.

```bash
pip install ruff
ruff format my_script.py
ruff check my_script.py
```

## Quick reference

- [ ] 4 spaces for indentation; lines within the documented limit
- [ ] Imports grouped and sorted
- [ ] `snake_case`, `UPPER_SNAKE_CASE`, `PascalCase`, and leading underscores used appropriately
- [ ] One space around operators; no extra space inside containers or in keyword arguments
- [ ] 2 blank lines around top-level definitions; 1 blank line between methods
- [ ] `is None` / `is not None` and direct truthiness checks
- [ ] `if __name__ == "__main__":` guard for executable scripts
