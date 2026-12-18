FROM python:3.12-slim
WORKDIR /app
COPY googlesend ./googlesend
ENV PYTHONUNBUFFERED=1 GOOGLESEND_HOST=0.0.0.0 GOOGLESEND_PORT=8787 GOOGLESEND_DB=/data/googlesend.db
RUN useradd -m app && mkdir -p /data && chown app /data
USER app
VOLUME /data
EXPOSE 8787
CMD ["python", "-m", "googlesend.server"]
