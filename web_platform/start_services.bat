@echo off

echo Starting Django...
start "Django Server" cmd /k "uv run manage.py runserver"

echo Starting Celery Gevent Worker...
start "Celery - Gevent" cmd /k "uv run celery -A web_platform worker --loglevel=info --pool=gevent"

echo Starting Celery Eventlet Worker...
start "Celery - Eventlet" cmd /k "uv run celery -A web_platform worker --loglevel=info --pool=eventlet"

echo All services started.