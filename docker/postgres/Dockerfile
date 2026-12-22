FROM pgvector/pgvector:0.8.0-pg17 AS builder

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        build-essential \
        ca-certificates \
        git \
        postgresql-server-dev-17 \
    && rm -rf /var/lib/apt/lists/*

RUN git clone --branch v1.2-20240606 --depth 1 https://github.com/pgbigm/pg_bigm.git /tmp/pg_bigm \
    && make -C /tmp/pg_bigm USE_PGXS=1 \
    && make -C /tmp/pg_bigm USE_PGXS=1 install \
    && rm -rf /tmp/pg_bigm

FROM pgvector/pgvector:0.8.0-pg17

COPY --from=builder /usr/lib/postgresql/17/lib/pg_bigm.so /usr/lib/postgresql/17/lib/pg_bigm.so
COPY --from=builder /usr/share/postgresql/17/extension/pg_bigm.control /usr/share/postgresql/17/extension/pg_bigm.control
COPY --from=builder /usr/share/postgresql/17/extension/pg_bigm--*.sql /usr/share/postgresql/17/extension/
