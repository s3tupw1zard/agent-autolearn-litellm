FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    APPROVER_STATE_FILE=/var/lib/approver/state.json

RUN groupadd --system approver \
    && useradd --system --gid approver --home-dir /var/lib/approver approver \
    && install -d -o approver -g approver -m 0700 /var/lib/approver

WORKDIR /app
COPY --chown=approver:approver . /app/approver

USER approver
ENTRYPOINT ["python", "-m", "approver"]
CMD ["run"]
