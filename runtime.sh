#!/bin/bash

# Get the directory of this script
DIR="$( cd "$( dirname "${BASH_SOURCE[0]}" )" && pwd )"
cd "$DIR"

# Activate the virtual environment if it exists
if [ -f "venv/bin/activate" ]; then
    source venv/bin/activate
else
    echo "Virtual environment not found at venv/. Creating one..."
    python3 -m venv venv
    source venv/bin/activate
    if [ -f "requirements.txt" ]; then
        pip install -r requirements.txt
    fi
fi

# Apply migrations just in case
python manage.py migrate

python manage.py recover_workers --watch &
QUICKRESUME_WATCHDOG_PID=$!
trap 'kill "$QUICKRESUME_WATCHDOG_PID" 2>/dev/null || true' EXIT INT TERM

# Start the Django development server
echo "Starting Django server..."
python manage.py runserver 0.0.0.0:8000
