FROM alpine:3.20
RUN adduser -D -u 10001 bloodgauge && mkdir -p /data && chown bloodgauge:bloodgauge /data
COPY build/bloodgauge /usr/local/bin/bloodgauge
USER bloodgauge
WORKDIR /data
EXPOSE 8080
ENV BLOODGAUGE_HOST=0.0.0.0 BLOODGAUGE_PORT=8080 BLOODGAUGE_DATA=/data
ENTRYPOINT ["/usr/local/bin/bloodgauge", "serve"]
