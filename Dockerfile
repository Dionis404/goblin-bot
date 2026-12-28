FROM node:22-bookworm-slim AS readiness-runtime
FROM python:3.13-slim-bookworm

WORKDIR /app

# Зависимости отдельным слоем для кэша
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Код
COPY shared/ ./shared/
COPY bot/ ./bot/
COPY jobs/ ./jobs/
COPY migrations/ ./migrations/
COPY --from=readiness-runtime /usr/local/bin/node /usr/local/bin/node
RUN apt-get update && apt-get install -y --no-install-recommends libatomic1 libstdc++6 \
    && rm -rf /var/lib/apt/lists/* && node --version
COPY readiness/ ./readiness/

# Не root: при RCE в зависимостях у процесса не будет прав root в контейнере
RUN useradd --system --no-create-home app
USER app

CMD ["python", "-m", "bot.main"]
