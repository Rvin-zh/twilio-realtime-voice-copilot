#!/usr/bin/env bash
# Output export lines for .env — safe for values with spaces.
python3 -c "
from pathlib import Path
import shlex
from dotenv import dotenv_values

for key, value in dotenv_values(Path('.env')).items():
    if key and value is not None:
        print(f'export {key}={shlex.quote(str(value))}')
"
