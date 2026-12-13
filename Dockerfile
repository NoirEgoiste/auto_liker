FROM ghcr.io/astral-sh/uv:0.12.18 AS uv
FROM python:3.12-slim-bookworm

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    UV_PYTHON_DOWNLOADS=never \
    UV_LINK_MODE=copy \
    PATH="/app/.venv/bin:$PATH"

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates libstdc++6 tini \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 1000 liker \
    && useradd --uid 1000 --gid 1000 --create-home liker
COPY --from=uv /uv /usr/local/bin/uv
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --extra twinby --no-install-project --python /usr/local/bin/python
COPY src ./src
COPY run.py ./run.py
RUN uv sync --locked --no-dev --extra twinby --no-editable --python /usr/local/bin/python \
    && install -d -o 1000 -g 1000 -m 0700 /app/.private/twinby/inspection

USER liker
STOPSIGNAL SIGINT
ENTRYPOINT ["/usr/bin/tini", "--", "/app/.venv/bin/python", "/app/run.py"]
CMD ["--help"]
