FROM postgres:17.9-bookworm
RUN apt-get update && apt-get install -y --no-install-recommends python3 python3-venv \
    && rm -rf /var/lib/apt/lists/* \
    && python3 -m venv /opt/patroni \
    && /opt/patroni/bin/pip install --no-cache-dir 'patroni[etcd3]==4.1.5' 'psycopg[binary]==3.3.9' \
    && install -d -m 0700 -o postgres -g postgres /var/lib/postgresql/patroni
ENV PATH="/opt/patroni/bin:/usr/lib/postgresql/17/bin:${PATH}" PYTHONUNBUFFERED=1
COPY patroni.yaml /etc/syndra/patroni.yaml
USER postgres
ENTRYPOINT ["patroni", "/etc/syndra/patroni.yaml"]
CMD []
