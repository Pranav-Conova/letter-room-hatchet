FROM python:3.13-slim

WORKDIR /app

COPY pyproject.toml ./
COPY letter_room ./letter_room
COPY scripts ./scripts
COPY take_home_pack ./take_home_pack

RUN pip install --no-cache-dir .
