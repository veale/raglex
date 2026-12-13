FROM python:3.12.16-slim-bookworm AS python
FROM postgres:16.14-bookworm
COPY --from=python /usr/local/ /usr/local/
RUN python -m pip install --no-cache-dir 'psycopg[binary]==3.3.4'
