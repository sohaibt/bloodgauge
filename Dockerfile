FROM debian:bookworm-slim
RUN useradd -r -s /usr/sbin/nologin bloodgauge && mkdir -p /data && chown bloodgauge:bloodgauge /data
COPY build/bloodgauge /usr/local/bin/bloodgauge
USER bloodgauge
WORKDIR /data
ENV BLOODGAUGE_HOST=0.0.0.0
ENV BLOODGAUGE_PORT=8080
ENV BLOODGAUGE_DB=/data/bloodgauge.db
EXPOSE 8080
ENTRYPOINT ["/usr/local/bin/bloodgauge", "serve"]
